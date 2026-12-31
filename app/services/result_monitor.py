"""Select newly broadcast quarterly results independently of database insertion order."""
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.models.result_monitor import ResultMonitor
from app.models.telegram_notification import TelegramNotification
from app.utils.logger import logger

IST = ZoneInfo("Asia/Kolkata")


def now_ist():
    return datetime.now(IST).replace(tzinfo=None, microsecond=0)


def publication(record):
    # A filing can be entered well after the exchange broadcast. Never substitute
    # a later creation time for a missing or malformed broadcast timestamp.
    stamp = record.get("broadcast_Date") or record.get("broadcastDate")
    try:
        return datetime.strptime(str(stamp), "%d-%b-%Y %H:%M:%S")
    except ValueError:
        return None


def revision_time(record):
    try:
        return datetime.strptime(str(record.get("revised_Date")), "%d-%b-%Y %H:%M:%S")
    except ValueError:
        return None


def period_end(record):
    try:
        return datetime.strptime(record.get("qe_Date") or record.get("toDate"), "%d-%b-%Y").date()
    except (TypeError, ValueError):
        return None


def completed_quarter(now):
    return now.date().replace(month=1 + 3 * ((now.month - 1) // 3), day=1) - timedelta(days=1)


def eligible_filings(db, repository, records, now):
    """Return eligible IDs by symbol. An empty first pass is intentional."""
    state = db.get(ResultMonitor, 1)
    if state is None:
        db.add(ResultMonitor(id=1, activated_ist=now))
        db.commit()
        logger.info("MONITOR | baseline saved at %s IST | no notifications", now)
        return {}

    cutoff = state.activated_ist
    end = completed_quarter(now)
    candidates = defaultdict(set)
    blocked = set()
    originals = set()
    revisions = []
    for record in records:
        symbol = record.get("symbol")
        if not symbol or period_end(record) != end:
            continue
        published = publication(record)
        seq = record.get("seq_Id") or record.get("seqNumber")
        # NSE revisions have a revised_Date and no broadcast_Date. They can
        # replace an unsent new original, but never trigger an alert alone.
        if record.get("type_Sub") == "Revision" or record.get("revised_Date"):
            revised = revision_time(record)
            if not revised or revised <= cutoff:
                blocked.add(symbol)
            elif revised <= now and seq:
                revisions.append((symbol, record.get("consolidated"), str(seq)))
            continue
        if not published or published <= cutoff or published.date() <= end:
            blocked.add(symbol)
        elif published <= now and seq:
            candidates[symbol].add(str(seq))
            originals.add((symbol, record.get("consolidated")))
    for symbol, basis, seq in revisions:
        if (symbol, basis) in originals:
            candidates[symbol].add(seq)

    # Include earlier filings no longer present in the current feed. A later
    # revision or second reporting basis must not reopen a delivered quarter.
    allowed = {}
    for symbol in candidates.keys() - blocked:
        ids = set()
        for row in repository.get_company_history(symbol):
            raw = row.raw_data or {}
            if period_end(raw) != end:
                continue
            stamp = publication(raw) or revision_time(raw)
            if not stamp or stamp <= cutoff or stamp.date() <= end:
                break
            ids.add(row.seq_number)
        else:
            if not ids:
                continue
            notified = db.query(TelegramNotification.id).filter(
                TelegramNotification.symbol == symbol,
                TelegramNotification.filing_identity.in_(ids),
            ).first()
            if not notified and candidates[symbol] & ids:
                allowed[symbol] = candidates[symbol] & ids
    return allowed
