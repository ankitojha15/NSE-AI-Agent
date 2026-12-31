"""
Full NSE integrated-filing sync and XBRL preparation.

The NSE integrated-filing feed is the single source of truth for
quarterly filings. It holds approximately 30,000 records across
about 31 pages of 1,000 filings. The legacy symbol endpoint stops
at Dec 2024 and cannot supply 2025-26 data, so this service reads
the full feed.

Two jobs:

1. sync_metadata
   Read the feed pages and store every filing (metadata only).
   This is fast, idempotent and safe to re-run.

2. ensure_company
   For one company, pick the three quarters needed for comparison
   (latest, previous quarter, same quarter last year) and parse the
   XBRL for each one. Re-parsing is done when data is missing,
   incomplete, or still in raw INR units.
"""

import calendar
from decimal import Decimal
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from app.models.company import Company
from app.repositories.financial_result_repository import (
    FinancialResultRepository,
)
from app.services.nse_service import NseService
from app.services.xbrl_parser import XBRLParser
from app.services.xbrl_service import XBRLService
from app.utils.logger import logger
from app.utils.quarter_utils import derive_period, exact_column, filing_order, quarter_label, reporting_basis


DATE_FORMATS = ("%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d")

# One HTTP client per worker thread. requests.Session is not
# thread-safe, and reusing a connection per thread avoids a new
# TCP/TLS handshake for every XBRL file.
_thread_local = threading.local()

# Flow metrics can be converted from a cumulative period to a single
# quarter by subtraction. EPS can have different share denominators.
FLOW_METRICS = (
    "sales", "revenue", "total_income", "interest_earned",
    "other_income", "total_expenses", "employee_expense",
    "finance_cost", "depreciation", "profit_before_tax", "tax",
    "ebitda", "operating_profit", "net_profit", "parent_pat",
)


class FeedSyncService:
    """Read the full NSE feed and prepare comparison quarters."""

    def __init__(
        self,
        db,
        nse_service=None,
        xbrl_service=None,
        parser=None,
    ):
        self.db = db
        self.nse = nse_service or NseService()
        self.xbrl = xbrl_service or XBRLService()
        self.parser = parser or XBRLParser()
        self.repository = FinancialResultRepository(db)
        self.failed_downloads = set()

    # ------------------------------------------------------------------
    # Metadata sync
    # ------------------------------------------------------------------

    PAGE_SIZE = 1000

    def _fetch_page(self, page: int):
        """Fetch one feed page. Returns the response dict or None."""
        try:
            return self.nse.get_integrated_financial_results(
                page=page, size=self.PAGE_SIZE
            )
        except Exception:
            logger.exception("FEED PAGE FAILED | page=%s", page)
            return None

    def sync_metadata(
        self,
        max_pages: int = 320,
        incremental: bool = False,
        delay: float = 0.15,
        progress_every: int = 25,
    ):
        """
        Read the integrated-filing feed and store new filings.

        Full sync reads pages from oldest to newest. New filings are
        inserted at page 1, so reading in reverse order prevents page
        shifts from skipping records.

        incremental=True reads from page 1 (newest) and stops when a
        full page contains no new sequence number. This is the normal
        daily run.
        """
        counts = {
            "pages": 0,
            "fetched": 0,
            "created": 0,
            "existing": 0,
            "failed": 0,
            "stopped_reason": None,
        }

        if incremental:
            pages = range(1, max_pages + 1)
        else:
            # Discover the feed size from page 1, then read the oldest
            # page first. Page-shift during the sync cannot skip rows.
            head = self._fetch_page(1)

            if head is None:
                counts["failed"] += 1
                counts["stopped_reason"] = "first_page_failed"
                return counts

            total_count = head.get("totalCount") or 0
            total_pages = max(
                1,
                (int(total_count) + self.PAGE_SIZE - 1) // self.PAGE_SIZE,
            )
            total_pages = min(total_pages, max_pages)
            pages = range(total_pages, 0, -1)

        for position, page in enumerate(pages, 1):
            response = self._fetch_page(page)

            if response is None:
                counts["failed"] += 1
                time.sleep(1)
                continue

            records = response.get("data") or []

            if not records:
                counts["stopped_reason"] = "empty_page"
                if incremental:
                    break
                continue

            counts["pages"] += 1
            counts["fetched"] += len(records)

            page_seqs = {}
            for record in records:
                seq = record.get("seq_Id") or record.get("seqNumber")
                if seq:
                    page_seqs[str(seq)] = record

            existing_seqs = self.repository.existing_seq_numbers(
                list(page_seqs)
            )

            new_on_page = 0

            for seq, record in page_seqs.items():
                if seq in existing_seqs:
                    counts["existing"] += 1
                    continue

                try:
                    self.repository.create(record)
                    counts["created"] += 1
                    new_on_page += 1
                except Exception:
                    logger.exception(
                        "FEED STORE FAILED | page=%s | seq=%s", page, seq
                    )
                    counts["failed"] += 1

            if position % progress_every == 1:
                print(
                    f"FEED SYNC | page {page} | fetched={counts['fetched']} "
                    f"created={counts['created']} existing={counts['existing']}"
                )

            if incremental and new_on_page == 0:
                counts["stopped_reason"] = "no_new_records"
                break

            if delay:
                time.sleep(delay)

        if counts["stopped_reason"] is None:
            counts["stopped_reason"] = "completed"

        logger.info("FEED SYNC COMPLETE | %s", counts)
        return counts

    # ------------------------------------------------------------------
    # Target quarter selection
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_date(value):
        if not value:
            return None
        for fmt in DATE_FORMATS:
            try:
                return datetime.strptime(value, fmt).date()
            except (ValueError, TypeError):
                continue
        return None

    @staticmethod
    def _is_quarter_period(from_date, to_date):
        if not from_date or not to_date:
            return False
        days = (to_date - from_date).days + 1
        return (from_date.day == 1 and from_date.month in (1, 4, 7, 10)
                and to_date.day == calendar.monthrange(to_date.year, to_date.month)[1]
                and 89 <= days <= 92)

    @staticmethod
    def _basis_of(row):
        return reporting_basis(
            row.consolidated or (row.raw_data or {}).get("consolidated")
        )

    def _quarter_index(self, symbol: str):
        """Return {(from_date, to_date): {basis: row}} for a symbol."""
        index = {}

        for row in self.repository.get_company_history(symbol):
            period = derive_period(row.raw_data or {})

            if not period:
                continue

            from_date = self._parse_date(period[0])
            to_date = self._parse_date(period[1])

            if not self._is_quarter_period(from_date, to_date):
                continue

            key = (from_date, to_date)
            basis = self._basis_of(row)
            bucket = index.setdefault(key, {})

            current = bucket.get(basis)

            if current is None or filing_order(row.raw_data) > filing_order(current.raw_data):
                bucket[basis] = row

        return index

    @staticmethod
    def _choose(bucket, preferred_basis):
        if not bucket:
            return None
        if preferred_basis in bucket:
            return bucket[preferred_basis]
        if "Consolidated" in bucket:
            return bucket["Consolidated"]
        if "Standalone" in bucket:
            return bucket["Standalone"]
        return next(iter(bucket.values()))

    def select_target_quarters(self, symbol: str):
        """
        Return the latest, previous-quarter and YoY rows for a company.

        The latest quarter controls the reporting basis. The same
        basis is used for the other two quarters when it exists.
        """
        index = self._quarter_index(symbol)

        if not index:
            return {
                "symbol": symbol,
                "basis": None,
                "latest": None,
                "previous": None,
                "yoy": None,
            }

        latest_key = max(index, key=lambda key: key[1])
        latest_bucket = index[latest_key]

        if "Consolidated" in latest_bucket:
            preferred_basis = "Consolidated"
        elif "Standalone" in latest_bucket:
            preferred_basis = "Standalone"
        else:
            preferred_basis = next(iter(latest_bucket))

        latest = self._choose(latest_bucket, preferred_basis)

        from_date, to_date = latest_key

        previous_key = (
            self._shift_month(from_date, -3),
            self._shift_month(to_date, -3),
        )
        yoy_key = (
            self._shift_month(from_date, -12),
            self._shift_month(to_date, -12),
        )

        # Prefer a complete standalone series over mixing reporting bases.
        latest_data = self._as_dict(latest.financial_data)
        keys = {"previous": previous_key, "yoy": yoy_key}
        if (preferred_basis == "Consolidated" and "Standalone" in latest_bucket
                and all("Standalone" in index.get(period, {}) for period in keys.values())
                and any("Consolidated" not in index.get(period, {})
                        and not exact_column(latest_data, name, *period)
                        for name, period in keys.items())):
            preferred_basis = "Standalone"
            latest = latest_bucket[preferred_basis]
            latest_data = self._as_dict(latest.financial_data)

        embedded = {
            name: column for name, period in keys.items()
            if (column := exact_column(latest_data, name, *period))
        }

        return {
            "symbol": symbol,
            "basis": preferred_basis,
            "embedded": embedded,
            "latest": (latest, from_date, to_date),
            "previous": (
                (self._choose(index.get(previous_key), preferred_basis),
                 *previous_key)
                if previous_key in index
                else None
            ),
            "yoy": (
                (self._choose(index.get(yoy_key), preferred_basis), *yoy_key)
                if yoy_key in index
                else None
            ),
            "periods": {
                "latest": latest_key,
                "previous": previous_key if previous_key in index else None,
                "yoy": yoy_key if yoy_key in index else None,
            },
        }

    @staticmethod
    def _shift_month(value, months):
        """Shift a date by whole months, clamped to the month end."""
        year = value.year + (value.month - 1 + months) // 12
        month = (value.month - 1 + months) % 12 + 1

        last_day = calendar.monthrange(year, month)[1]
        is_month_end = value.day == calendar.monthrange(
            value.year, value.month
        )[1]

        # Quarter end dates are month ends. Keep them as month ends.
        day = last_day if is_month_end else min(value.day, last_day)

        return value.replace(year=year, month=month, day=day)

    # ------------------------------------------------------------------
    # XBRL preparation
    # ------------------------------------------------------------------

    @staticmethod
    def _as_dict(value):
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                return parsed if isinstance(parsed, dict) else {}
            except (ValueError, TypeError):
                return {}
        return {}

    def _needs_parse(self, row):
        data = self._as_dict(row.financial_data)

        # Some legacy rows carry a placeholder URL (".../-"). The file
        # does not exist, so a retry cannot succeed.
        url = row.xbrl_url or ""
        if not url or url.rstrip("/").endswith("/-") or "example.com" in url:
            return False

        if not data or data.get("mislabelled_cumulative"):
            return True

        # A parse was already attempted and the filing has no usable
        # sales or net profit. Another download will not help. A
        # --force run retries.
        if data.get("parse_unresolved"):
            return False

        # A cumulative period is not a quarter yet. Parse or derive it
        # before it is used for a comparison.
        if data.get("is_cumulative"):
            # A previous attempt already established that the quarter
            # cannot be derived (for example, Q1 is missing). Do not
            # download the same file again. A --force run retries.
            if data.get("cumulative_unresolved"):
                return False
            return True

        if data.get("sales") is None or data.get("net_profit") is None:
            return True

        # Old rows hold raw INR values. Re-parse only when a value is
        # above the crore threshold. Small values are already in crore
        # (and test fixtures also use small values).
        if data.get("unit") != "crore" and data.get("conversion_factor") != 10_000_000:
            monetary = (
                "sales", "revenue", "total_income", "other_income",
                "ebitda", "operating_profit", "net_profit", "parent_pat",
                "profit_before_tax", "tax",
            )
            for key in monetary:
                value = data.get(key)
                if isinstance(value, (int, float)) and abs(value) > 500_000:
                    return True

        return False

    def _parse_row(self, row, from_date, to_date):
        if not row.xbrl_url or row.xbrl_url in self.failed_downloads:
            return None

        # Test fixtures use example.com. Never call the network for them.
        if "example.com" in row.xbrl_url:
            return None

        try:
            xml = self.xbrl.download_xbrl(row.xbrl_url)
            root = self.parser.parse(xml)

            data = self.parser.extract_with_comparatives(root, from_date, to_date)

            if not isinstance(data, dict):
                return None

            if data.get("sales") is None or data.get("net_profit") is None:
                data = dict(data)
                data["parse_unresolved"] = True

            self.repository.update_financial_data(row.seq_number, data)

            logger.info(
                "XBRL PARSED | symbol=%s | seq=%s | period=%s -> %s",
                row.symbol,
                row.seq_number,
                from_date.strftime("%d-%b-%Y"),
                to_date.strftime("%d-%b-%Y"),
            )

            return data

        except Exception:
            self.failed_downloads.add(row.xbrl_url)
            logger.warning(
                "XBRL PARSE FAILED | symbol=%s | seq=%s",
                row.symbol,
                row.seq_number,
                exc_info=True,
            )
            return None

    @staticmethod
    def _subtract_quarters(cumulative, previous):
        """
        Convert cumulative half-year data to one quarter.

        quarter = cumulative (H1) - previous quarter (Q1)
        """
        if not cumulative or not previous:
            return None

        if cumulative.get("currency", "INR") != previous.get("currency", "INR"):
            return None
        if cumulative.get("unit", "crore") != previous.get("unit", "crore"):
            return None
        quarter = {}
        for metric in FLOW_METRICS:
            cum_value = cumulative.get(metric)
            prev_value = previous.get(metric)
            if cum_value is not None and prev_value is not None:
                quarter[metric] = Decimal(str(cum_value)) - Decimal(str(prev_value))

        if quarter.get("sales") is None or quarter.get("net_profit") is None:
            return None

        sales = quarter["sales"]

        if quarter.get("operating_profit") is not None and sales:
            quarter["opm"] = quarter["operating_profit"] * 100 / sales

        if quarter.get("net_profit") is not None and sales:
            quarter["net_profit_margin"] = quarter["net_profit"] * 100 / sales

        quarter = {key: float(value) for key, value in quarter.items()}
        quarter["currency"] = cumulative.get("currency", "INR")
        quarter["unit"] = "crore"
        quarter["conversion_factor"] = 10_000_000

        return quarter

    def _derive_cumulative_quarters(self, symbol):
        """
        Convert any cumulative target quarter into a single quarter.

        Some Q2 filings publish only Apr-Sep figures. The exact
        quarter is H1 minus Q1. If Q1 data is unavailable, the
        cumulative row stays flagged and is not used in comparisons.
        """
        targets = self.select_target_quarters(symbol)
        basis = targets.get("basis")

        if not basis:
            return 0

        index = self._quarter_index(symbol)
        derived = 0

        for key in ("latest", "previous", "yoy"):
            item = targets.get(key)

            if item is None:
                continue

            row, from_date, to_date = item
            data = self._as_dict(row.financial_data)

            if not data.get("is_cumulative"):
                continue

            previous_key = (
                self._shift_month(from_date, -3),
                self._shift_month(to_date, -3),
            )

            # Never subtract a standalone quarter from consolidated H1.
            previous_row = index.get(previous_key, {}).get(self._basis_of(row))

            if (data.get("period_from") != previous_key[0].isoformat()
                    or data.get("period_to") != to_date.isoformat()):
                continue
            previous_data = exact_column(data, "previous", *previous_key)
            if not previous_data and previous_row is not None:
                if self._needs_parse(previous_row):
                    self._parse_row(previous_row, *previous_key)
                previous_data = self._as_dict(previous_row.financial_data)

            quarter = None
            if previous_data and not previous_data.get("is_cumulative"):
                quarter = self._subtract_quarters(data, previous_data)

            if quarter is None:
                # Keep the cumulative row, but remember that it could
                # not be converted. This stops repeated downloads.
                if not data.get("cumulative_unresolved"):
                    data = dict(data)
                    data["cumulative_unresolved"] = True
                    self.repository.update_financial_data(
                        row.seq_number, data
                    )
                continue

            quarter["comparatives"] = data.get("comparatives", {})
            quarter["derived_from_cumulative"] = True
            quarter["cumulative_period_from"] = data.get("period_from")
            quarter["cumulative_period_to"] = data.get("period_to")
            quarter["period_from"] = from_date.strftime("%Y-%m-%d")
            quarter["period_to"] = to_date.strftime("%Y-%m-%d")
            quarter["period_days"] = (to_date - from_date).days + 1
            quarter["is_cumulative"] = False

            self.repository.update_financial_data(row.seq_number, quarter)
            derived += 1

            logger.info(
                "CUMULATIVE DERIVED | symbol=%s | seq=%s | %s -> %s",
                symbol, row.seq_number,
                data.get("period_from"), data.get("period_to"),
            )

        return derived

    def refresh_comparatives(self, target):
        """Recover exact columns from a legacy XBRL without replacing its totals."""
        row, start, end = target
        data = self._as_dict(row.financial_data)
        url = row.xbrl_url
        if ("comparatives" in data or not url or url in self.failed_downloads
                or "example.com" in url or url.endswith("/-")):
            return False
        try:
            root = self.parser.parse(self.xbrl.download_xbrl(url))
            fresh = self.parser.extract_with_comparatives(root, start, end)
        except Exception:
            self.failed_downloads.add(url)
            logger.warning("Comparative refresh failed for %s", row.symbol, exc_info=True)
            return False
        if fresh.get("is_cumulative") or any(
            fresh.get(k) != data.get(k) for k in ("sales", "net_profit", "currency", "unit")
        ):
            return False
        self.repository.update_financial_data(
            row.seq_number, dict(data, comparatives=fresh["comparatives"])
        )
        return bool(fresh["comparatives"])

    def ensure_company(self, symbol: str, force: bool = False):
        """Prepare the three comparison quarters for one company."""
        targets = self.select_target_quarters(symbol)

        result = {
            "symbol": symbol,
            "basis": targets["basis"],
            "latest": self._period_label(targets["latest"]),
            "previous": self._period_label(targets["previous"]),
            "yoy": self._period_label(targets["yoy"]),
            "parsed": 0,
            "ready": 0,
            "failed": 0,
        }

        for key in ("latest", "previous", "yoy"):
            target = targets.get(key)

            if target is None:
                continue

            row, from_date, to_date = target

            if key != "latest" and not force:
                latest = self._as_dict(targets["latest"][0].financial_data)
                if exact_column(latest, key, from_date, to_date):
                    continue

            # Refresh legacy latest rows once if comparative columns are needed.
            data = self._as_dict(row.financial_data)
            refresh = (key == "latest" and "comparatives" not in data
                       and any(not targets.get(k) for k in ("previous", "yoy"))
                       and row.xbrl_url and not row.xbrl_url.endswith("/-"))
            if force or refresh or self._needs_parse(row):
                parsed = self._parse_row(row, from_date, to_date)
                if parsed is None:
                    result["failed"] += 1
                    continue
                result["parsed"] += 1

        result["derived"] = self._derive_cumulative_quarters(symbol)

        targets = self.select_target_quarters(symbol)

        result["ready"] = sum(self.usable_targets(targets).values())

        return result

    @staticmethod
    def _period_label(target):
        if not target:
            return None
        _, from_date, to_date = target
        return quarter_label(
            from_date.strftime("%d-%b-%Y"),
            to_date.strftime("%d-%b-%Y"),
        )["label"]

    # ------------------------------------------------------------------
    # Bulk preparation and coverage
    # ------------------------------------------------------------------

    def all_symbols(self):
        symbols = set()

        try:
            for (symbol,) in self.db.query(Company.symbol).all():
                if symbol:
                    symbols.add(symbol)
        except Exception:
            logger.exception("COMPANY SYMBOL QUERY FAILED")

        try:
            from sqlalchemy import text

            rows = self.db.execute(
                text(
                    "SELECT DISTINCT symbol FROM financial_results "
                    "WHERE symbol IS NOT NULL"
                )
            ).fetchall()

            for (symbol,) in rows:
                if symbol:
                    symbols.add(symbol)

        except Exception:
            logger.exception("FILING SYMBOL QUERY FAILED")

        return sorted(symbols)

    def _download_and_parse(self, xbrl_url, from_date, to_date, delay=0.0):
        """
        Download and parse one XBRL file.

        Runs in a worker thread. It does no database work, so the
        main thread stays the only writer.
        """
        if not xbrl_url or "example.com" in xbrl_url:
            return None

        if delay:
            time.sleep(delay)

        try:
            client = getattr(_thread_local, "xbrl", None)

            if client is None:
                client = XBRLService()
                _thread_local.xbrl = client

            xml = client.download_xbrl(xbrl_url)
            root = self.parser.parse(xml)

            return self.parser.extract_with_comparatives(root, from_date, to_date)

        except Exception:
            logger.warning(
                "XBRL DOWNLOAD/PARSE FAILED | url=%s", xbrl_url,
                exc_info=True,
            )
            return None

    def ensure_all(
        self,
        symbols=None,
        limit=None,
        force=False,
        delay=0.0,
        progress_every=100,
        workers=6,
    ):
        """
        Prepare the three comparison quarters for many companies.

        Downloads run in a small thread pool. Database writes happen
        in the main thread, so one SQLAlchemy session is enough.
        """
        symbols = symbols or self.all_symbols()

        if limit is not None:
            symbols = symbols[:limit]

        summary = {
            "companies": len(symbols),
            "ready": 0,
            "partial": 0,
            "empty": 0,
            "parsed": 0,
            "derived": 0,
            "failed": 0,
            "results": [],
        }

        # Build one plan per company and a flat list of downloads.
        plans = []
        tasks = []

        for symbol in symbols:
            targets = self.select_target_quarters(symbol)

            plan = {
                "symbol": symbol,
                "basis": targets["basis"],
                "latest": self._period_label(targets["latest"]),
                "previous": self._period_label(targets["previous"]),
                "yoy": self._period_label(targets["yoy"]),
                "targets": targets,
                "parsed": 0,
                "derived": 0,
                "failed": 0,
            }

            plan_index = len(plans)
            plans.append(plan)

            for key in ("latest", "previous", "yoy"):
                target = targets.get(key)

                if target is None:
                    continue

                row, from_date, to_date = target

                if not force and not self._needs_parse(row):
                    continue

                tasks.append(
                    (
                        plan_index,
                        key,
                        row.seq_number,
                        row.xbrl_url,
                        from_date,
                        to_date,
                    )
                )

        completed = 0

        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = {
                pool.submit(
                    self._download_and_parse, url, from_date, to_date, delay
                ): (plan_index, seq_number)
                for plan_index, key, seq_number, url, from_date, to_date in tasks
            }

            for future in as_completed(futures):
                plan_index, seq_number = futures[future]
                plan = plans[plan_index]

                try:
                    data = future.result()
                except Exception:
                    data = None

                if isinstance(data, dict) and data:
                    try:
                        self.repository.update_financial_data(seq_number, data)
                        plan["parsed"] += 1
                    except Exception:
                        logger.exception(
                            "XBRL STORE FAILED | seq=%s", seq_number
                        )
                        plan["failed"] += 1
                else:
                    plan["failed"] += 1

                completed += 1

                if completed % progress_every == 0:
                    print(
                        f"XBRL PREP | downloads {completed}/{len(tasks)} | "
                        f"parsed={sum(p['parsed'] for p in plans)} "
                        f"failed={sum(p['failed'] for p in plans)}"
                    )

        # Convert cumulative targets to single quarters, then compute
        # readiness after all writes.
        for plan in plans:
            ready = 0

            try:
                plan["derived"] = self._derive_cumulative_quarters(
                    plan["symbol"]
                )
                plan["targets"] = self.select_target_quarters(plan["symbol"])
            except Exception:
                plan["derived"] = 0
                logger.exception(
                    "CUMULATIVE DERIVE FAILED | symbol=%s", plan["symbol"]
                )

            targets = self.select_target_quarters(plan["symbol"])
            ready = sum(self.usable_targets(targets).values())

            plan["ready"] = ready
            summary["parsed"] += plan["parsed"]
            summary["failed"] += plan["failed"]
            summary["derived"] += plan["derived"]
            summary["results"].append(
                {k: v for k, v in plan.items() if k != "targets"}
            )

            if ready == 3:
                summary["ready"] += 1
            elif ready > 0:
                summary["partial"] += 1
            else:
                summary["empty"] += 1

        logger.info("XBRL PREP COMPLETE | %s", {
            key: value for key, value in summary.items() if key != "results"
        })
        return summary

    def _usable_quarter(self, item):
        """Return True when a selected quarter has sales and net profit."""
        if not item:
            return False

        data = self._as_dict(item[0].financial_data)

        if data.get("is_cumulative") or data.get("mislabelled_cumulative"):
            return False

        return (
            data.get("sales") is not None
            and data.get("net_profit") is not None
        )

    def usable_targets(self, targets):
        """Automated reports require one basis for all three periods."""
        return {
            key: key in targets.get("embedded", {}) or (
                self._usable_quarter(targets.get(key))
                and self._basis_of(targets[key][0]) == targets["basis"]
            )
            for key in ("latest", "previous", "yoy")
        }

    def coverage(self):
        """Return a coverage report for the whole database."""
        symbols = self.all_symbols()
        report = {
            "companies": len(symbols),
            "latest": 0,
            "qoq": 0,
            "yoy": 0,
            "ready_all": 0,
            "usable_latest": 0,
            "usable_qoq": 0,
            "usable_yoy": 0,
            "usable_all": 0,
        }

        for symbol in symbols:
            targets = self.select_target_quarters(symbol)

            present = {
                key: bool(targets.get(key)) or key in targets.get("embedded", {})
                for key in ("latest", "previous", "yoy")
            }
            usable = self.usable_targets(targets)

            if present["latest"]:
                report["latest"] += 1
            if present["previous"]:
                report["qoq"] += 1
            if present["yoy"]:
                report["yoy"] += 1
            if all(present.values()):
                report["ready_all"] += 1

            if usable["latest"]:
                report["usable_latest"] += 1
            if usable["previous"]:
                report["usable_qoq"] += 1
            if usable["yoy"]:
                report["usable_yoy"] += 1
            if all(usable.values()):
                report["usable_all"] += 1

        return report
