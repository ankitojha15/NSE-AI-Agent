from datetime import datetime
from unittest.mock import patch

from app.models.result_monitor import ResultMonitor
from app.services.result_monitor import completed_quarter
from app.services.telegram_service import TelegramService
from test_pipeline import (
    FakeAIService, FakeNseService, FakeQdrantClient, equity_record, full_quarters,
    make_db, make_pipeline,
)
from test_telegram_service import FakePost


def poll(db, records, minute, post, ai):
    nse = FakeNseService([equity_record("ABC")], records)
    telegram = TelegramService(db=db, bot_token="TEST", chat_id="123", post=post)
    pipeline = make_pipeline(db, nse, ai, FakeQdrantClient(), telegram)
    with patch("app.services.pipeline_service.now_ist", return_value=datetime(2026, 4, 20, 12, minute)):
        return pipeline.run(new_results_only=True)


def record(stamp="20-Apr-2026 12:01:00", seq=101):
    return dict(full_quarters()[0], broadcast_Date=stamp, creation_Date="20-Apr-2026 12:03:00",
                seq_Id=str(seq))


def test_no_backlog_even_after_restart_or_revision():
    db, post, ai = make_db(), FakePost(), FakeAIService()
    old = record("20-Apr-2026 11:59:00")
    assert poll(db, [old], 0, post, ai)["companies"] == []
    db.close()
    assert poll(db, [record(seq=205)], 10, post, ai)["companies"] == []
    assert not post.calls and not ai.calls


def test_late_import_unknown_future_and_wrong_quarter_are_silent():
    db, post, ai = make_db(), FakePost(), FakeAIService()
    history = full_quarters()[1:]
    poll(db, history, 0, post, ai)
    for i, stamp in enumerate(["20-Apr-2026 11:59:59", None, "invalid", "20-Apr-2026 12:00:00",
                               "20-Apr-2026 12:59:00"]):
        r = dict(record(stamp, 400+i), symbol=f"OLD{i}")
        assert not poll(db, [r], 10, post, ai)["companies"]
    assert not poll(db, [dict(record(), qe_Date="31-DEC-2025", seq_Id="600")], 10, post, ai)["companies"]
    assert not post.calls and not ai.calls


def test_delivery_retries_once_then_stays_silent_across_restarts():
    db, post, ai = make_db(), FakePost(), FakeAIService()
    poll(db, full_quarters()[1:], 0, post, ai)
    failed = poll(db, [record()], 10, FakePost(error=RuntimeError("offline")), ai)
    assert not failed["success"]
    assert failed["companies"][0]["telegram_status"] == "failed"
    db.close()
    assert poll(db, [record()], 20, post, ai)["companies"][0]["telegram_status"] == "sent"
    db.close()
    assert not poll(db, [record()], 30, post, ai)["companies"]
    assert not poll(db, [dict(record(seq=900), consolidated="Consolidated")], 40, post, ai)["companies"]
    assert len(post.calls) == 1


def test_no_activation_on_discovery_failure_and_no_incomplete_alert():
    db, post, ai = make_db(), FakePost(), FakeAIService()
    assert not poll(db, [], 0, post, ai)["success"]
    assert db.get(ResultMonitor, 1) is None
    poll(db, full_quarters()[1:2], 1, post, ai)
    assert poll(db, [record("20-Apr-2026 12:02:00")], 10, post, ai)["companies_insufficient"] == 1
    assert not post.calls and not ai.calls


def test_exact_filing_guard_and_quarter_rollover():
    assert completed_quarter(datetime(2027, 1, 1)).isoformat() == "2026-12-31"
    db, post, ai = make_db(), FakePost(), FakeAIService()
    poll(db, full_quarters()[1:], 0, post, ai)
    with patch("app.services.pipeline_service.eligible_filings", return_value={"ABC": {"999"}}):
        result = poll(db, [record()], 10, post, ai)
    assert "filing_outside_monitor_window" in result["companies"][0]["review_reasons"]
    assert not ai.calls and not post.calls


def test_revision_never_triggers_alone_and_vector_outage_does_not_block_alert():
    db, post, ai = make_db(), FakePost(), FakeAIService()
    poll(db, full_quarters()[1:], 0, post, ai)
    revision = dict(record(None, 700), type_Sub="Revision", revised_Date="20-APR-2026 12:05:00",
                    creation_Date="20-Apr-2026 12:05:10")
    assert not poll(db, [revision], 10, post, ai)["companies"]
    with patch("app.services.pipeline_service.PipelineService._store_in_qdrant",
               side_effect=ConnectionError("offline")):
        result = poll(db, [record(), revision], 20, post, ai)
    assert result["companies"][0]["telegram_status"] == "sent"
    assert len(post.calls) == 1
    assert not poll(db, [record(), revision], 30, post, ai)["companies"]


def test_scheduler_always_uses_new_results_mode():
    from app.scheduler import nse_scheduler
    with patch.object(nse_scheduler, "SessionLocal"), patch.object(nse_scheduler, "PipelineService") as service:
        service.return_value.run.return_value = dict(success=True, companies_success=0,
            companies_insufficient=0, companies_review=0, companies_failed=0, duration_seconds=1)
        nse_scheduler._poll()
    assert service.return_value.run.call_args.kwargs["new_results_only"] is True
