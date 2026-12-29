"""Run the original script-style checks under pytest, with NSE offline."""
import json
import sys
from importlib import import_module
from unittest.mock import patch

import pytest


@pytest.mark.parametrize("module", [
    "test_api", "test_comparison_analysis", "test_telegram_service",
    "test_financial_contract", "test_analysis_workflow",
])
def test_offline_checks(module):
    with patch("app.services.nse_service.NseService.get_financial_results", return_value=[]):
        import_module(module).main()


def test_json_report(monkeypatch, capsys):
    from app.scripts import compare_results
    from test_pipeline import FakeNseService, equity_record, full_quarters, make_db

    fake = FakeNseService([equity_record("ABC")], full_quarters())
    monkeypatch.setattr(compare_results, "SessionLocal", make_db)
    monkeypatch.setattr("app.services.pipeline_service.NseService", lambda: fake)
    monkeypatch.setattr(sys, "argv", ["compare_results", "--limit", "1"])
    capsys.readouterr()
    assert compare_results.main() == 0
    output = json.loads(capsys.readouterr().out)
    comparison = output["companies"][0]["comparison"]
    assert comparison["latest_seq"] == "101"
    assert comparison["qoq"]["sales"]["growth_percent"] == 33.33
    assert comparison["yoy"]["sales"]["growth_percent"] == 14.29


def test_timeout_budget_and_no_second_download(monkeypatch):
    import requests
    from test_pipeline import (FakeNseService, FakeAIService, FakeQdrantClient,
                               full_quarters, make_pipeline, make_db, equity_record)
    filings = full_quarters()
    filings[1].update(xbrl="https://nsearchives.nseindia.com/slow.xml", financial_data=None)
    nse = FakeNseService([equity_record("ABC")], filings)
    pipeline = make_pipeline(make_db(), nse, FakeAIService(), FakeQdrantClient())
    with patch("app.services.http_client.time.sleep") as sleep, patch(
        "requests.Session.get", side_effect=requests.ReadTimeout()
    ) as get:
        result = pipeline.run(comparisons_only=True)
        assert result["companies_insufficient"] == 1
        assert result["companies"][0]["comparison"]["yoy"]
        assert get.call_count == 2
        assert get.call_args.kwargs["timeout"] == (5, 12)
        sleep.assert_called_once_with(1)
        pipeline.run(comparisons_only=True)
        assert get.call_count == 4
