from app.repositories.financial_result_repository import FinancialResultRepository
from app.services.xbrl_parser import XBRLParser
from app.services.xbrl_service import XBRLService
from app.utils.logger import logger
from app.utils.quarter_utils import quarter_label

# Exactly the 5 quarters the user specified for FY25-26 coverage
# FY25-26 is Apr2025-Mar2026 (4 quarters) + Jan-Mar2025 (Q4 FY24-25) as YoY base = 5
REQUIRED_QUARTERS = [
    ("01-Jan-2025", "31-Mar-2025", "Q4 FY2024-25"),
    ("01-Apr-2025", "30-Jun-2025", "Q1 FY2025-26"),
    ("01-Jul-2025", "30-Sep-2025", "Q2 FY2025-26"),
    ("01-Oct-2025", "31-Dec-2025", "Q3 FY2025-26"),
    ("01-Jan-2026", "31-Mar-2026", "Q4 FY2025-26"),
    # Q1 FY2026-27 is the current latest, also fetched via recent feed, but ensure it exists
    ("01-Apr-2026", "30-Jun-2026", "Q1 FY2026-27"),
]


class FullHistoryBackfillService:
    """
    Ensures every NSE listed company has 4-5 quarterly filings stored
    for the exact FY25-26 periods, without confusion.

    - Fetches each required quarter explicitly via NSE corporates-financial-results
      with symbol + period=Quarterly + exact fromDate/toDate.
    - Validates exact (fromDate, toDate) match, rejects Annual/Half-Yearly.
    - Deduplicates by (fromDate, toDate) — standalone/consolidated duplicates count as one.
    - Uses XBRL quarterly context (OneD) not annual (FourD) via expected_from/to.
    - Duplicate-safe via FinancialResultRepository.create (seqNumber unique).
    """

    def __init__(self, db, nse_service):
        self.db = db
        self.nse_service = nse_service
        self.repository = FinancialResultRepository(db)
        self.xbrl_service = XBRLService()
        self.parser = XBRLParser()

    def _is_quarterly(self, record) -> bool:
        """Reject Annual/Half-Yearly filings."""
        period = (record.get("period") or record.get("relatingTo") or "").lower()
        if not period:
            return True
        if "annual" in period or "half" in period:
            return False
        return True

    def _fetch_quarter(self, symbol: str, from_date: str, to_date: str, label: str):
        """Fetch one exact quarterly filing for a symbol, or None."""
        try:
            results = self.nse_service.get_financial_results(
                symbol=symbol, period="Quarterly", from_date=from_date, to_date=to_date
            )
            if isinstance(results, dict):
                candidates = results.get("data") or results.get("results") or []
            else:
                candidates = results or []

            # Filter to exact period and quarterly only, prefer consolidated
            exact = []
            for rec in candidates:
                if not self._is_quarterly(rec):
                    continue
                if rec.get("fromDate") == from_date and rec.get("toDate") == to_date:
                    # Also ensure symbol matches (case-insensitive)
                    if rec.get("symbol", "").upper() != symbol.upper():
                        continue
                    exact.append(rec)

            if not exact:
                logger.info(f"FULL HISTORY MISSING | {symbol} {label} {from_date}->{to_date} | candidates: {len(candidates)}")
                return None

            # Prefer consolidated, then most recent filing
            def sort_key(r):
                is_consol = 1 if (r.get("consolidated") or "").lower() == "consolidated" else 0
                return (is_consol, r.get("creation_Date") or "")

            exact.sort(key=sort_key, reverse=True)
            chosen = exact[0]
            logger.info(f"FULL HISTORY FOUND | {symbol} {label} {from_date}->{to_date} seq={chosen.get('seqNumber')} ({len(exact)} exact candidates)")
            return chosen

        except Exception:
            logger.exception(f"FULL HISTORY FETCH FAILED | {symbol} {label}")
            return None

    def _store_quarter(self, record, from_date: str, to_date: str):
        """Store a quarterly filing with XBRL quarterly-context extraction, duplicate-safe."""
        seq = record.get("seqNumber") or record.get("seq_Id")
        if not seq:
            return None

        if self.repository.get_by_seq_number(str(seq)):
            logger.info(f"FULL HISTORY EXISTS | seq={seq} {from_date}->{to_date}")
            return self.repository.get_by_seq_number(str(seq))

        # XBRL quarterly extraction
        if record.get("xbrl"):
            try:
                xml = self.xbrl_service.download_xbrl(record["xbrl"])
                root = self.parser.parse(xml)
                record["financial_data"] = self.parser.extract_financial_data(
                    root, expected_from=from_date, expected_to=to_date
                )
            except Exception as e:
                logger.warning(f"FULL HISTORY XBRL FAILED | seq={seq} {e}")

        # Normalize keys for repository.create
        if "seq_Id" not in record and "seqNumber" in record:
            record["seq_Id"] = record["seqNumber"]
        if "symbol" not in record and "sym" in record:
            record["symbol"] = record["sym"]

        try:
            created = self.repository.create(record)
            logger.info(f"FULL HISTORY STORED | seq={seq} {from_date}->{to_date}")
            return created
        except Exception:
            logger.exception(f"FULL HISTORY STORE FAILED | seq={seq}")
            return None

    def ensure_company_history(self, symbol: str):
        """Ensure the 5 required quarters for one company, return summary."""
        stored = 0
        found = 0
        missing = []

        for from_date, to_date, label in REQUIRED_QUARTERS:
            # Check if we already have this exact quarter in DB (by period, not just any quarter)
            has = False
            for q in self.repository.get_company_history(symbol):
                raw = q.raw_data or {}
                if raw.get("fromDate") == from_date and raw.get("toDate") == to_date:
                    has = True
                    break
                # Also check derived period (legacy)
                from app.utils.quarter_utils import derive_period
                period = derive_period(raw)
                if period == (from_date, to_date):
                    has = True
                    break

            if has:
                found += 1
                continue

            # Fetch from NSE
            rec = self._fetch_quarter(symbol, from_date, to_date, label)
            if rec is None:
                missing.append(f"{label} {from_date}->{to_date}")
                continue

            created = self._store_quarter(rec, from_date, to_date)
            if created:
                stored += 1
                found += 1
            else:
                missing.append(f"{label} {from_date}->{to_date}")

        total = len(REQUIRED_QUARTERS)
        logger.info(f"FULL HISTORY SUMMARY | {symbol} found={found}/{total} stored={stored} missing={missing}")
        return {"symbol": symbol, "found": found, "stored": stored, "missing": missing, "total": total}

    def ensure_all_companies(self, symbols: list[str] = None, limit: int = None):
        """Ensure history for every listed company (or given subset)."""
        if symbols is None:
            # Every listed company from Company table + any with filings
            from app.models.company import Company
            try:
                symbols = [s[0] for s in self.db.query(Company.symbol).all() if s[0]]
            except Exception:
                symbols = []

            # Also include any symbol seen in financial_results (covers newly listed before company sync)
            try:
                from sqlalchemy import text
                extra = self.db.execute(text("SELECT DISTINCT symbol FROM financial_results WHERE symbol IS NOT NULL")).fetchall()
                for (sym,) in extra:
                    if sym and sym not in symbols:
                        symbols.append(sym)
            except Exception:
                pass

            symbols = sorted(set(symbols))

        if limit is not None:
            symbols = symbols[:limit]

        results = []
        for idx, sym in enumerate(symbols, 1):
            logger.info(f"FULL HISTORY PROGRESS | {idx}/{len(symbols)} {sym}")
            res = self.ensure_company_history(sym)
            results.append(res)

        total_found = sum(r["found"] for r in results)
        total_missing = sum(len(r["missing"]) for r in results)
        logger.info(f"FULL HISTORY COMPLETE | companies={len(symbols)} found={total_found} missing={total_missing}")
        return results
