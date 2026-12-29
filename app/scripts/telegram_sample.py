"""Preview five saved comparisons. Pass --send to deliver this batch once."""
import argparse
import json
import time
from datetime import date
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from app.database.database import SessionLocal
from app.services.report_quality import review_reasons
from app.services.telegram_service import TelegramService


def sample(report):
    if not report.get("success"):
        raise ValueError("Comparison run did not succeed")
    end = date.fromisoformat(report["target_quarter_end"])
    batch = {}
    for row in report["companies"]:
        if row["status"] != "ok":
            continue
        data = row["comparison"]
        if not data.get("latest_seq") or data.get("basis_mixed") or review_reasons(data, end):
            continue
        if not all({"sales", "net_profit"} <= data[k].keys() for k in ("qoq", "yoy")):
            continue
        batch[row["symbol"]] = dict(data, basis=row["basis"])
        if len(batch) == 5:
            return batch
    raise ValueError("Fewer than five eligible companies")


def deliver(batch, service):
    if not service.enabled:
        raise ValueError("Telegram credentials missing")
    if service.db is None or len(batch) != 5:
        raise ValueError("Requires five companies and a notification database")
    for symbol, data in batch.items():
        # Never replace a previously sent sample with a sixth company.
        result = service.send_analysis_notification(symbol=symbol, analysis=data)
        print(symbol, result["status"], flush=True)
        if result["status"] not in {"sent", "duplicate"}:
            return 1
        if result["status"] == "sent":
            time.sleep(1.1)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--send", action="store_true")
    args = parser.parse_args()
    try:
        batch = sample(json.loads(Path("quarterly-results.json").read_text()))
        if not args.send:
            service = TelegramService()
            for symbol, data in batch.items():
                print(service._build_message(symbol, data, {}), end="\n\n")
            return 0
        with SessionLocal() as db:
            return deliver(batch, TelegramService(db=db))
    except SQLAlchemyError:
        print("Cannot check notification history. Check MySQL and migrations.")
    except (ValueError, KeyError, OSError) as exc:
        print("Check quarterly-results.json and Telegram configuration:", type(exc).__name__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
