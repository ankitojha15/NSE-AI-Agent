import calendar
from decimal import Decimal, ROUND_HALF_UP
import math
import json
from datetime import datetime

from app.repositories.financial_result_repository import (
    FinancialResultRepository
)
from app.utils.logger import logger
from app.utils.quarter_utils import exact_column, filing_order, quarter_label, reporting_basis

from app.services.feed_sync_service import FeedSyncService
from app.services.report_quality import extreme_sales

# --- Unit normalization (crore) ---
# XBRL parser normalizes monetary values to crore (÷10M) for
# iso4217 measures. Historical rows stored before that fix still
# hold raw INR values (e.g. 5,776,500,000). EPS is per-share,
# margins are percentages — never monetary.
CRORE = 10_000_000
MONETARY_METRICS = frozenset({
    "sales", "revenue", "total_income", "other_income",
    "total_expenses", "employee_expense", "finance_cost",
    "depreciation", "profit_before_tax", "tax",
    "ebitda", "operating_profit", "net_profit", "parent_pat",
})
EPS_METRICS = frozenset({"basic_eps", "diluted_eps"})
# Any absolute monetary value above this is almost certainly raw INR.
_RAW_THRESHOLD = 500_000


DATE_FORMATS = (
    "%d-%b-%Y",
    "%d-%m-%Y",
    "%Y-%m-%d",
    "%d/%m/%Y",
)


GROWTH_METRICS = (
    "sales",
    "revenue",
    "ebitda",
    "operating_profit",
    "net_profit",
    "parent_pat",
    "basic_eps",
    "diluted_eps",
)


MARGIN_METRICS = (
    "opm",
    "net_profit_margin",
)


def _display(value):
    """Round only at the report boundary, after computing changes."""
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _snapshot(data):
    return {
        key: _display(value) if isinstance(value, float) and key in REPORT_METRICS else value
        for key, value in data.items()
    } if data else data


REPORT_METRICS = MONETARY_METRICS.union(EPS_METRICS, MARGIN_METRICS, {"interest_earned"})


class FinancialAnalysisService:
    """
    Canonical service for QoQ and YoY financial comparison.

    Comparison rules:
    - QoQ compares the latest quarter with its immediately preceding
      consecutive quarter. A gap in reporting periods is never treated
      as a QoQ comparison.
    - YoY compares the latest quarter with the same quarter of the
      previous year.
    - Only valid, numeric values are compared. Missing, zero, invalid
      or non-numeric values are handled safely.
    - Mismatched or unrelated reporting periods are never compared.

    This is the single source of truth for comparison logic (the
    previous FinancialComparisonService has been consolidated here).
    """

    def __init__(self, db):
        self.db = db
        self.repository = FinancialResultRepository(db)

    # ----------------------------------------------------------
    # Date / value helpers
    # ----------------------------------------------------------

    @staticmethod
    def _parse_date(value):
        """
        Parse an NSE quarter date into a datetime.

        Returns None when the value is missing or unparseable.
        """

        if not value:
            return None

        if isinstance(value, datetime):
            return value

        for fmt in DATE_FORMATS:
            try:
                return datetime.strptime(str(value), fmt)
            except ValueError:
                continue

        return None

    @staticmethod
    def _add_months(date_value, months):
        """
        Shift a date by a number of months, clamping to the last day
        of the target month when necessary.
        """

        month_index = date_value.month - 1 + months
        year = date_value.year + (month_index // 12)
        month = (month_index % 12) + 1

        last_day = calendar.monthrange(year, month)[1]
        is_month_end = date_value.day == calendar.monthrange(
            date_value.year, date_value.month
        )[1]

        # Quarter end dates are month ends. Keep them as month ends,
        # so 30-Jun becomes 31-Mar, not 30-Mar.
        day = last_day if is_month_end else min(date_value.day, last_day)

        return date_value.replace(
            year=year,
            month=month,
            day=day
        )

    @staticmethod
    def _to_number(value):
        """
        Coerce a value to a float.

        Returns None for missing, boolean or non-numeric values.
        """

        if value is None or isinstance(value, bool):
            return None

        try:
            number = float(value)
            return number if math.isfinite(number) else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _normalize_money(metric: str, value: float | None, financial_data: dict | None = None) -> float | None:
        """
        Ensure a monetary value is in crore, exactly once.

        - EPS / margin metrics are never converted.
        - If the financial_data dict explicitly says unit==crore, value
          is already normalized (from XBRL parser).
        - Otherwise, values with |value| > _RAW_THRESHOLD are treated
          as raw INR and divided by CRORE.
        """
        if value is None:
            return None
        if metric in EPS_METRICS:
            return value
        if metric in ("opm", "net_profit_margin"):
            return value
        # financial_data itself carries unit info from XBRL parser
        if financial_data and financial_data.get("unit") == "crore":
            return value
        if isinstance(financial_data, dict) and financial_data.get("conversion_factor") == CRORE:
            return value
        if metric in MONETARY_METRICS and abs(value) > _RAW_THRESHOLD:
            return value / CRORE
        return value

    @staticmethod
    def _as_dict(value):
        """Return a dict from JSON column data, or an empty dict."""
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                return parsed if isinstance(parsed, dict) else {}
            except (ValueError, TypeError):
                return {}
        return {}

    @staticmethod
    def _normalized_data(raw_financial: dict | str | None, raw_row_data: dict | None = None) -> dict:
        """Return a copy of financial_data with monetary values normalized to crore."""
        raw_financial = FinancialAnalysisService._as_dict(raw_financial)
        if not raw_financial:
            return {}
        # Use the financial_data's own unit marker to decide if already normalized
        out = {}
        for k, v in raw_financial.items():
            if k == "comparatives":
                continue
            if k in ("currency", "unit", "conversion_factor"):
                out[k] = v
                continue
            num = FinancialAnalysisService._to_number(v)
            if num is None:
                out[k] = v
                continue
            out[k] = FinancialAnalysisService._normalize_money(k, num, raw_financial)
        return out

    # ----------------------------------------------------------
    # Quarter collection
    # ----------------------------------------------------------

    @staticmethod
    def _basis_of(result):
        return reporting_basis(
            result.consolidated or (result.raw_data or {}).get("consolidated")
        )

    # ----------------------------------------------------------
    # Metric comparison
    # ----------------------------------------------------------

    def _compare_metrics(self, current_data, previous_data):
        """
        Compare two quarters metric by metric.

        Growth metrics (crore / EPS) report a percentage growth.
        Margin metrics (percentages) report a change in percentage
        points.

        A metric is included only when both values are present and
        numeric. Growth is reported as None when the previous value is
        zero or negative, because a percentage against a loss or a zero
        base is not meaningful. The raw values are still returned.
        """

        current_data = current_data or {}
        previous_data = previous_data or {}

        comparison = {}

        for metric in GROWTH_METRICS:

            current = self._to_number(current_data.get(metric))
            previous = self._to_number(previous_data.get(metric))

            if current is None or previous is None:
                continue

            growth_percent = None

            if previous > 0:
                base = Decimal(str(previous))
                growth_percent = _display((Decimal(str(current)) - base) * 100 / base)

            comparison[metric] = {
                "latest": _display(current),
                "previous": _display(previous),
                "growth_percent": growth_percent,
            }

        for metric in MARGIN_METRICS:

            current = self._to_number(current_data.get(metric))
            previous = self._to_number(previous_data.get(metric))

            if current is None or previous is None:
                continue

            comparison[metric] = {
                "latest": _display(current),
                "previous": _display(previous),
                "change": _display(Decimal(str(current)) - Decimal(str(previous))),
            }

        return comparison

    # ----------------------------------------------------------
    # Main comparison
    # ----------------------------------------------------------

    @staticmethod
    def _is_quarterly_candidate(cand: dict) -> bool:
        """Reject Annual / Half-Yearly filings; accept Quarterly or unspecified."""
        period = (cand.get("period") or cand.get("relatingTo") or "").strip().lower()
        if not period:
            return True
        if "annual" in period or "half" in period or "yearly" in period and "quarter" not in period:
            return False
        # Explicit non-quarterly period field
        if period and "quarter" not in period:
            # e.g. period = "Annual" already handled, but be conservative
            if period in ("annual", "half-yearly", "half yearly", "yearly"):
                return False
        return True

    @staticmethod
    def _extract_candidates(results) -> list:
        if isinstance(results, dict):
            return results.get("data") or results.get("results") or []
        return results or []

    def _collect_exact_yoy_matches(self, candidates: list, target_from, target_to, symbol) -> list:
        """Return all candidates whose derived period exactly equals the YoY target."""
        matches = []
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            if (cand.get("symbol") or cand.get("sym")) != symbol:
                continue
            if not (cand.get("seqNumber") or cand.get("seq_Id")):
                continue
            if not self._is_quarterly_candidate(cand):
                continue
            raw_from = cand.get("fromDate")
            raw_to = cand.get("toDate")
            if not raw_from or not raw_to:
                from app.utils.quarter_utils import get_quarter_from_qe_date
                q = get_quarter_from_qe_date(cand.get("qe_Date") or cand.get("period"))
                if q:
                    raw_from, raw_to = q
            c_from = self._parse_date(raw_from)
            c_to = self._parse_date(raw_to)
            if c_from is None or c_to is None:
                continue
            if c_from == target_from and c_to == target_to:
                # Persist canonical dates even when NSE returns numeric dates.
                normalized = dict(
                    cand, symbol=symbol, qe_Date=c_to.strftime("%d-%b-%Y"),
                    fromDate=c_from.strftime("%d-%b-%Y"),
                    toDate=c_to.strftime("%d-%b-%Y"),
                )
                matches.append((normalized, c_from, c_to))
        return matches

    @staticmethod
    def _choose_best_yoy_candidate(matches: list, latest_consolidated: str | None):
        """
        Deterministically choose one filing when multiple exact-period
        candidates exist (e.g. standalone + consolidated duplicates).
        Prefer the same reporting basis as the current quarter.
        """
        if not matches:
            return None
        preferred = reporting_basis(latest_consolidated)
        return max(matches, key=lambda item: (
            reporting_basis(item[0].get("consolidated")) == preferred,
            filing_order(item[0]),
        ))

    def _persist_yoy_candidate(self, cand: dict, c_from, c_to, symbol: str):
        """XBRL extraction + duplicate-safe persistence for a YoY candidate."""
        seq = cand.get("seqNumber") or cand.get("seq_Id")
        if seq and not self.repository.exists(str(seq)):
            if cand.get("xbrl"):
                try:
                    from app.services.xbrl_parser import XBRLParser
                    from app.services.xbrl_service import XBRLService
                    xbrl_svc = XBRLService()
                    parser = XBRLParser()
                    xml = xbrl_svc.download_xbrl(cand["xbrl"])
                    root = parser.parse(xml)
                    cand["financial_data"] = parser.extract_financial_data(
                        root,
                        expected_from=c_from.strftime("%d-%b-%Y") if hasattr(c_from, "strftime") else c_from,
                        expected_to=c_to.strftime("%d-%b-%Y") if hasattr(c_to, "strftime") else c_to,
                    )
                except Exception:
                    pass
            if "symbol" not in cand and "sym" in cand:
                cand["symbol"] = cand["sym"]
            if "seq_Id" not in cand and "seqNumber" in cand:
                cand["seq_Id"] = cand["seqNumber"]
            try:
                created = self.repository.create(cand)
                logger.info(
                    "YOY HISTORICAL STORED | symbol: %s | seq: %s | period: %s → %s",
                    symbol, seq, c_from.strftime("%d-%b-%Y"), c_to.strftime("%d-%b-%Y"),
                )
                item = {"result": created, "from_date": c_from, "to_date": c_to}
                return item
            except Exception:
                logger.warning(
                    "YOY HISTORICAL STORE FAILED | symbol: %s | seq: %s",
                    symbol, seq, exc_info=True,
                )
        else:
            existing = self.repository.get_by_seq_number(str(seq)) if seq else None
            if existing:
                item = {"result": existing, "from_date": c_from, "to_date": c_to}
                return item
        return None

    def recover_latest(self, symbol, expected_end, nse):
        """Look for a newer filing only for this symbol and exact quarter."""
        end = datetime.combine(expected_end, datetime.min.time())
        start = end.replace(month=end.month - 2, day=1)
        try:
            response = nse.get_financial_results(symbol=symbol, period="Quarterly")
        except Exception:
            logger.warning("Latest filing lookup failed for %s", symbol, exc_info=True)
            return
        matches = self._collect_exact_yoy_matches(
            self._extract_candidates(response), start, end, symbol
        )
        chosen = self._choose_best_yoy_candidate(matches, "Consolidated")
        if chosen:
            self.repository.create(chosen[0])

    def backfill_missing_quarters(self, symbol, targets, nse):
        """Use one NSE history request for both missing comparison periods."""
        if not targets["latest"]:
            return
        latest, start, end = targets["latest"]
        missing = [months for key, months in (("previous", -3), ("yoy", -12))
                   if key not in targets.get("embedded", {})
                   and (targets[key] is None or self._basis_of(targets[key][0]) != targets["basis"])]
        if not missing:
            return

        # FeedSyncService uses dates. Historical matches use datetimes.
        start = datetime.combine(start, datetime.min.time())
        end = datetime.combine(end, datetime.min.time())
        try:
            response = nse.get_financial_results(symbol=symbol, period="Quarterly")
        except Exception:
            logger.warning("Quarter history unavailable for %s", symbol, exc_info=True)
            return

        candidates = self._extract_candidates(response)
        inserted = 0
        for months in missing:
            matches = self._collect_exact_yoy_matches(
                candidates, self._add_months(start, months),
                self._add_months(end, months), symbol,
            )
            chosen = self._choose_best_yoy_candidate(matches, targets["basis"])
            if chosen and reporting_basis(chosen[0].get("consolidated")) == targets["basis"]:
                # Store metadata first. FeedSyncService handles XBRL parsing.
                self.repository.create(chosen[0])
                inserted += 1
        return inserted

    def _yoy_historical_lookup(self, symbol: str, target_from, target_to, latest_basis):
        """
        Try to find the YoY quarter beyond the current DB.

        Searches multiple existing NSE financial-results sources:
          1) corporates-financial-results with symbol + exact date range
          2) corporates-financial-results with symbol-only (period=Quarterly),
             filtered locally for exact target period.

        Only exact (from_date, to_date) quarterly matches are accepted.
        Persisted quarters are reused. Retry misses on later runs.
        """
        from_str = target_from.strftime("%d-%m-%Y")
        to_str = target_to.strftime("%d-%m-%Y")
        total_checked = 0

        try:
            from app.services.nse_service import NseService

            nse = NseService()

            # --- Source 1: date-filtered quarterly lookup (most precise) ---
            logger.info(
                "YOY SEARCH SOURCE | symbol: %s | source: corporates-financial-results (period=Quarterly, date-filtered) | target: %s → %s",
                symbol, from_str, to_str,
            )
            try:
                results = nse.get_financial_results(
                    symbol=symbol, period="Quarterly", from_date=from_str, to_date=to_str,
                )
            except Exception:
                logger.warning("YOY SEARCH SOURCE FAILED | symbol: %s | source: date-filtered", symbol, exc_info=True)
                results = []
            candidates = self._extract_candidates(results)
            total_checked += len(candidates)
            matches = self._collect_exact_yoy_matches(candidates, target_from, target_to, symbol)
            if matches:
                chosen = self._choose_best_yoy_candidate(matches, latest_basis)
                cand, c_from, c_to = chosen
                logger.info(
                    "YOY MATCH: FOUND | symbol: %s | source: date-filtered | seq=%s | period: %s → %s | candidates exact: %d/%d",
                    symbol, cand.get("seqNumber") or cand.get("seq_Id"), c_from.strftime("%d-%b-%Y"), c_to.strftime("%d-%b-%Y"), len(matches), len(candidates),
                )
                persisted = self._persist_yoy_candidate(cand, c_from, c_to, symbol)
                if persisted:
                    return persisted

            # --- Source 2: symbol-only quarterly lookup, local exact-period filter (fallback) ---
            logger.info(
                "YOY SEARCH SOURCE | symbol: %s | source: corporates-financial-results (period=Quarterly, symbol-only) | target: %s → %s",
                symbol, from_str, to_str,
            )
            try:
                results2 = nse.get_financial_results(symbol=symbol, period="Quarterly")
            except Exception:
                logger.warning("YOY SEARCH SOURCE FAILED | symbol: %s | source: symbol-only", symbol, exc_info=True)
                results2 = []
            candidates2 = self._extract_candidates(results2)
            total_checked += len(candidates2)
            matches2 = self._collect_exact_yoy_matches(candidates2, target_from, target_to, symbol)
            if matches2:
                chosen = self._choose_best_yoy_candidate(matches2, latest_basis)
                cand, c_from, c_to = chosen
                logger.info(
                    "YOY MATCH: FOUND | symbol: %s | source: symbol-only | seq=%s | period: %s → %s | candidates exact: %d/%d",
                    symbol, cand.get("seqNumber") or cand.get("seq_Id"), c_from.strftime("%d-%b-%Y"), c_to.strftime("%d-%b-%Y"), len(matches2), len(candidates2),
                )
                persisted = self._persist_yoy_candidate(cand, c_from, c_to, symbol)
                if persisted:
                    return persisted

            logger.info(
                "YOY MATCH: NOT FOUND after historical search | symbol: %s | target: %s → %s | candidates checked total: %d (date-filtered: %d, symbol-only: %d)",
                symbol, from_str, to_str, total_checked, len(candidates), len(candidates2) if 'candidates2' in locals() else 0,
            )
        except Exception:
            logger.warning(
                "YOY HISTORICAL SEARCH FAILED | symbol: %s",
                symbol, exc_info=True,
            )

        return None

    @staticmethod
    def _has_core_metrics(data):
        data = FinancialAnalysisService._as_dict(data)

        # A cumulative half-year period is not a quarter.
        if data.get("is_cumulative") or data.get("mislabelled_cumulative"):
            return False

        return (
            data.get("sales") is not None
            and data.get("net_profit") is not None
        )

    def _ensure_financial_data(self, item, *, allow_download=True):
        """
        Return normalized data for a selected quarter.

        If the stored XBRL data is missing or incomplete, parse the
        filing once and save the result. This repairs old rows and
        bank/insurance rows that the older parser could not read.
        """
        if item.get("column"):
            return self._normalized_data(item["column"])
        result = item["result"]
        data = self._as_dict(result.financial_data)

        # Scheduled preparation already attempted these filings.
        if not allow_download:
            if data.get("is_cumulative") or data.get("mislabelled_cumulative"):
                return {}
            return self._normalized_data(data, result.raw_data or {})

        if data.get("is_cumulative"):
            # Convert H1 cumulative data to a single quarter
            # (H1 - Q1), then read the row again.
            try:
                FeedSyncService(self.db).ensure_company(result.symbol)
                current = self.repository.get_by_seq_number(
                    result.seq_number
                )
                data = self._as_dict(
                    current.financial_data if current else None
                )
            except Exception:
                logger.warning(
                    "CUMULATIVE DERIVATION FAILED | symbol=%s | seq=%s",
                    result.symbol,
                    result.seq_number,
                    exc_info=True,
                )

            if data.get("is_cumulative"):
                return {}

        if self._has_core_metrics(data):
            return self._normalized_data(data, result.raw_data or {})

        url = result.xbrl_url or (result.raw_data or {}).get("xbrl")

        # Do not call the network for test fixtures or empty URLs.
        if url and "nsearchives" in url:
            try:
                from app.services.xbrl_parser import XBRLParser
                from app.services.xbrl_service import XBRLService

                xml = XBRLService().download_xbrl(url)
                parser = XBRLParser()
                parsed = parser.extract_with_comparatives(
                    parser.parse(xml), item["from_date"], item["to_date"]
                )

                if isinstance(parsed, dict) and parsed:
                    self.repository.update_financial_data(
                        result.seq_number, parsed
                    )
                    data = parsed

                    if parsed.get("is_cumulative"):
                        FeedSyncService(self.db).ensure_company(
                            result.symbol
                        )
                        current = self.repository.get_by_seq_number(
                            result.seq_number
                        )
                        data = self._as_dict(
                            current.financial_data if current else None
                        )

            except Exception:
                logger.warning(
                    "ON-DEMAND XBRL PARSE FAILED | symbol=%s | seq=%s",
                    result.symbol,
                    result.seq_number,
                    exc_info=True,
                )

        if data.get("is_cumulative") or data.get("mislabelled_cumulative"):
            return {}
        return self._normalized_data(data, result.raw_data or {})

    def compare_latest_results(self, symbol: str, *, lookup_missing=True):
        """
        Compare the latest quarter of a company:

        - QoQ against the immediately previous quarter.
        - YoY against the same quarter of the previous year.

        The same reporting basis (consolidated or standalone) is used
        for all three quarters when it exists.

        No approximate period is ever used. When an exact quarter is
        missing, the comparison is empty and a reason is returned.
        """
        feed = FeedSyncService(self.db)
        targets = feed.select_target_quarters(symbol)

        empty = {
            "symbol": symbol,
            "basis": None,
            "basis_mixed": False,
            "qoq": {},
            "yoy": {},
            "latest": {},
            "previous": {},
            "same_quarter_last_year": {},
            "latest_raw_data": {},
            "latest_seq": None,
            "previous_seq": None,
            "yoy_seq": None,
            "message": "Not enough valid quarterly data available",
            "qoq_search_exhausted": False,
            "qoq_search_reason": None,
            "yoy_search_exhausted": False,
            "yoy_search_reason": None,
            "periods": {
                "latest": None,
                "previous": None,
                "yoy": None,
            },
        }

        if not targets["latest"]:
            return empty

        latest_row, start, end = targets["latest"]
        basis = targets["basis"]
        latest_key = (datetime.combine(start, datetime.min.time()),
                      datetime.combine(end, datetime.min.time()))
        latest = {
            "result": latest_row, "from_date": latest_key[0],
            "to_date": latest_key[1], "basis": basis,
        }
        latest_data = self._ensure_financial_data(latest, allow_download=lookup_missing)

        def comparison_item(name, dates):
            target = targets[name]
            # Prefer the original matching filing, then the comparative
            # column in the latest XBRL. Preserve the actual source ID.
            column = exact_column(self._as_dict(latest_row.financial_data), name, *dates)
            # Prefer an exact comparative disclosure over an anomalous
            # historical snapshot. Do not rescale by guessing a unit.
            historical = self._as_dict(target[0].financial_data) if target else {}
            prefer_column = (
                column and extreme_sales(latest_data.get("sales"), historical.get("sales"))
                and column["sales"] > 0
                and not extreme_sales(latest_data.get("sales"), column["sales"])
            )
            if column and (prefer_column or not feed._usable_quarter(target)
                           or self._basis_of(target[0]) != basis):
                return {"result": latest_row, "basis": basis, "column": column,
                        "from_date": dates[0], "to_date": dates[1]}
            if target:
                return {"result": target[0], "basis": self._basis_of(target[0]),
                        "from_date": dates[0], "to_date": dates[1]}
            return None

        previous_key = tuple(self._add_months(d, -3) for d in latest_key)
        previous = comparison_item("previous", previous_key)

        qoq_search_exhausted = False
        qoq_search_reason = None

        if previous is None:
            # Exact historical lookup only. No approximate match.
            previous = self._yoy_historical_lookup(
                symbol, previous_key[0], previous_key[1], basis
            ) if lookup_missing else None

            if previous is not None:
                previous["basis"] = self._basis_of(previous["result"])
            else:
                qoq_search_exhausted = True
                qoq_search_reason = (
                    "no quarterly filing for the previous period "
                    f"{previous_key[0].strftime('%d-%b-%Y')} -> "
                    f"{previous_key[1].strftime('%d-%b-%Y')}"
                )

                logger.info(
                    "QOQ MATCH: NOT FOUND | symbol: %s | target: %s -> %s",
                    symbol,
                    previous_key[0].strftime("%d-%b-%Y"),
                    previous_key[1].strftime("%d-%b-%Y"),
                )

        # ----------------------------------------------------------
        # Exact same quarter last year (YoY)
        # ----------------------------------------------------------

        yoy_key = (
            self._add_months(latest_key[0], -12),
            self._add_months(latest_key[1], -12),
        )

        yoy = comparison_item("yoy", yoy_key)

        yoy_search_exhausted = False
        yoy_search_reason = None

        if yoy is None:
            yoy = self._yoy_historical_lookup(
                symbol, yoy_key[0], yoy_key[1], basis
            ) if lookup_missing else None

            if yoy is not None:
                yoy["basis"] = self._basis_of(yoy["result"])
            else:
                yoy_search_exhausted = True
                target_label = quarter_label(
                    yoy_key[0].strftime("%d-%b-%Y"),
                    yoy_key[1].strftime("%d-%b-%Y"),
                )

                yoy_search_reason = (
                    f"no filing for {target_label['label']} "
                    f"({yoy_key[0].strftime('%d-%b-%Y')} -> "
                    f"{yoy_key[1].strftime('%d-%b-%Y')})"
                )

                logger.info(
                    "YOY MATCH: NOT FOUND | symbol: %s | target: %s -> %s",
                    symbol,
                    yoy_key[0].strftime("%d-%b-%Y"),
                    yoy_key[1].strftime("%d-%b-%Y"),
                )

        # ----------------------------------------------------------
        # Normalize and compare
        # ----------------------------------------------------------

        previous_data = (
            self._ensure_financial_data(previous, allow_download=lookup_missing) if previous else {}
        )
        yoy_data = self._ensure_financial_data(yoy, allow_download=lookup_missing) if yoy else {}

        if previous and previous["basis"] != basis:
            previous_data = {}
            qoq_search_reason = "Previous quarter uses a different reporting basis"
        if yoy and yoy["basis"] != basis:
            yoy_data = {}
            yoy_search_reason = "Prior year uses a different reporting basis"

        if previous_data and previous_data.get("currency", "INR") != latest_data.get("currency", "INR"):
            previous_data = {}
            qoq_search_reason = "Previous quarter uses a different currency"
        if yoy_data and yoy_data.get("currency", "INR") != latest_data.get("currency", "INR"):
            yoy_data = {}
            yoy_search_reason = "Prior year uses a different currency"

        if not latest_data:
            unusable = (
                "latest quarter data is unusable; the filing may be "
                "cumulative only or the XBRL could not be parsed"
            )
            qoq_search_exhausted = True
            qoq_search_reason = qoq_search_reason or unusable
            yoy_search_exhausted = True
            yoy_search_reason = yoy_search_reason or unusable

        if previous is not None and not previous_data:
            qoq_search_exhausted = True
            qoq_search_reason = qoq_search_reason or (
                "the previous quarter filing has no usable quarterly "
                "data; it may be cumulative only"
            )

        if yoy is not None and not yoy_data:
            yoy_search_exhausted = True
            yoy_search_reason = yoy_search_reason or (
                "the same quarter last year has no usable quarterly "
                "data; it may be cumulative only"
            )

        latest_label = quarter_label(
            latest["from_date"].strftime("%d-%b-%Y"),
            latest["to_date"].strftime("%d-%b-%Y"),
        )

        logger.info(
            "PERIOD DIAGNOSTICS | symbol: %s | basis: %s | "
            "CURRENT: %s | PREVIOUS: %s | YOY: %s",
            symbol,
            basis,
            latest_label["range"],
            (
                f"{previous['from_date'].strftime('%d-%b-%Y')} -> "
                f"{previous['to_date'].strftime('%d-%b-%Y')}"
                if previous else "none"
            ),
            (
                f"{yoy['from_date'].strftime('%d-%b-%Y')} -> "
                f"{yoy['to_date'].strftime('%d-%b-%Y')}"
                if yoy else "none"
            ),
        )

        def _period(item):
            if not item:
                return None
            return {
                "from": item["from_date"].strftime("%d-%b-%Y"),
                "to": item["to_date"].strftime("%d-%b-%Y"),
            }

        basis_mixed = bool(
            (previous and previous.get("basis") != basis)
            or (yoy and yoy.get("basis") != basis)
        )

        return {
            "symbol": symbol,
            "basis": basis,
            "basis_mixed": basis_mixed,
            "embedded_periods": [name for name, item in (("previous", previous), ("yoy", yoy))
                                 if item and item.get("column")],

            "latest_seq": latest["result"].seq_number,
            "latest_date": latest["result"].filing_date,

            "previous_seq": (
                previous["result"].seq_number if previous else None
            ),
            "previous_date": (
                previous["result"].filing_date if previous else None
            ),

            "yoy_seq": (
                yoy["result"].seq_number if yoy else None
            ),

            "qoq": (
                self._compare_metrics(latest_data, previous_data)
                if previous else {}
            ),

            "yoy": (
                self._compare_metrics(latest_data, yoy_data)
                if yoy else {}
            ),

            "latest": _snapshot(latest_data),
            "previous": _snapshot(previous_data),
            "same_quarter_last_year": _snapshot(yoy_data),

            "latest_raw_data": latest["result"].raw_data or {},

            "periods": {
                "latest": _period(latest),
                "previous": _period(previous),
                "yoy": _period(yoy),
            },

            "qoq_search_exhausted": qoq_search_exhausted,
            "qoq_search_reason": qoq_search_reason,
            "yoy_search_exhausted": yoy_search_exhausted,
            "yoy_search_reason": yoy_search_reason,
        }
