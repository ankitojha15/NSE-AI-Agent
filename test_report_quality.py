from app.models.company import Company
from app.repositories.company_repository import CompanyRepository
from app.services.report_quality import audit_saved_report
from test_pipeline import (
    FakeAIService, FakeNseService, FakeQdrantClient, FakeTelegramService,
    equity_record, filing, full_quarters, make_db, make_pipeline,
)


def test_isin_rename_preserves_id_and_live_collision_is_not_merged():
    db = make_db()
    repo = CompanyRepository(db)
    original, _ = repo.upsert(equity_record("OLD"))
    record = dict(equity_record("NEW"), isin=original.isin)
    nse = FakeNseService([record], [])
    assert nse.sync_listed_companies(db)["updated"] == 1
    assert repo.get_by_symbol("NEW").id == original.id
    assert repo.get_by_symbol("OLD") is None
    assert nse.sync_listed_companies(db)["unchanged"] == 1
    nse = FakeNseService([record, dict(record, symbol="OTHER")], [])
    summary = nse.sync_listed_companies(db)
    assert summary["conflicts"] == ["NEW", "OTHER"]
    assert summary["failed"] == 0
    assert db.query(Company).count() == 1


def setup_pipeline(filings):
    nse = FakeNseService([equity_record("ABC")], filings)
    ai, telegram = FakeAIService(), FakeTelegramService()
    return make_pipeline(make_db(), nse, ai, FakeQdrantClient(), telegram), nse, ai, telegram


def test_stale_company_is_held_then_recovered_before_delivery():
    records = full_quarters() + [filing("XYZ", "30-Jun-2026", 900, None)]
    pipeline, nse, ai, telegram = setup_pipeline(records)
    summary = pipeline.run(max_companies=1)
    assert summary["companies_review"] == 1
    assert summary["companies"][0]["review_reasons"] == ["reporting_period_mismatch"]
    assert ai.calls == telegram.calls == []
    nse.get_financial_results = lambda **kw: [
        filing("ABC", "30-Jun-2026", 110, {"sales": 480, "net_profit": 60})]
    recovered = pipeline.run(max_companies=1)
    assert recovered["companies_success"] == 1
    assert ai.calls == telegram.calls == ["ABC"]


def test_outlier_stays_visible_but_is_not_sent():
    records = full_quarters()
    records[-1]["financial_data"]["sales"] = 1
    pipeline, _, ai, telegram = setup_pipeline(records)
    report = pipeline.run(comparisons_only=True)
    row = report["companies"][0]
    assert row["review_reasons"] == ["yoy_sales_ratio_over_100"]
    assert row["comparison"]["yoy"]["sales"]["previous"] == 1
    assert pipeline.run()["companies_review"] == 1
    assert ai.calls == telegram.calls == []
    row["status"] = "ok"
    assert audit_saved_report(report)["companies_success"] == 0
    assert audit_saved_report(report)["companies_review"] == 1


def test_exact_latest_disclosure_can_repair_bad_historical_comparison():
    records = full_quarters()
    records[-1]["financial_data"]["sales"] = 1
    records[0]["financial_data"]["comparatives"] = {"yoy": {
        "period_from": "2025-01-01", "period_to": "2025-03-31",
        "sales": 350, "net_profit": 55,
    }}
    pipeline, _, _, _ = setup_pipeline(records)
    report = pipeline.run(comparisons_only=True)
    row = report["companies"][0]
    assert row["status"] == "ok"
    assert row["comparison"]["embedded_periods"] == ["yoy"]
    assert row["comparison"]["yoy"]["sales"]["previous"] == 350


def test_conflicting_master_does_not_publish():
    pipeline, nse, ai, telegram = setup_pipeline(full_quarters())
    nse._companies.append(dict(nse._companies[0], symbol="OTHER"))
    report = pipeline.run()
    assert report["companies_review"] == 1
    assert report["companies"][0]["review_reasons"] == ["isin_conflict"]
    assert ai.calls == telegram.calls == []
