"""
Tests for the full-feed quarter selection and multi-taxonomy parser.

These tests use an in-memory database and never call NSE.
"""

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from unittest.mock import patch

from app.database.models import Base
from app.repositories.financial_result_repository import (
    FinancialResultRepository,
)
from app.services.feed_sync_service import FeedSyncService
from app.services.financial_analysis_service import FinancialAnalysisService
from app.services.xbrl_parser import XBRLParser


def make_db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)()


def filing(symbol, qe_date, seq, data, consolidated="Consolidated"):
    return {
        "seq_Id": str(seq),
        "symbol": symbol,
        "cmName": symbol + " Limited",
        "creation_Date": "10-Aug-2026 12:00:00",
        "qe_Date": qe_date,
        "audited": "Un-Audited",
        "consolidated": consolidated,
        "xbrl": None,
        "financial_data": data,
    }


def seed(db, filings):
    repo = FinancialResultRepository(db)
    for item in filings:
        repo.create(item)


def test_target_quarters_and_basis():
    db = make_db()

    seed(db, [
        filing("ABC", "30-SEP-2026", 1, {"sales": 400, "net_profit": 60}),
        filing("ABC", "30-SEP-2026", 2, {"sales": 390, "net_profit": 58}, "Standalone"),
        filing("ABC", "30-JUN-2026", 3, {"sales": 300, "net_profit": 50}),
        filing("ABC", "30-SEP-2025", 4, {"sales": 350, "net_profit": 55}, "Standalone"),
    ])

    service = FeedSyncService(db)
    targets = service.select_target_quarters("ABC")

    assert targets["basis"] == "Consolidated"
    assert targets["latest"][1].strftime("%d-%b-%Y") == "01-Jul-2026"
    assert targets["previous"][1].strftime("%d-%b-%Y") == "01-Apr-2026"
    assert targets["yoy"][1].strftime("%d-%b-%Y") == "01-Jul-2025"

    analysis = FinancialAnalysisService(db).compare_latest_results("ABC")
    assert analysis["basis"] == "Consolidated"
    assert analysis["basis_mixed"] is True  # YoY has only standalone
    assert analysis["qoq"] != {}
    assert analysis["yoy"] == {}
    assert "reporting basis" in analysis["yoy_search_reason"]

    db.close()


def test_revision_order_is_independent_of_insert_order():
    db = make_db()
    revised = filing("ABC", "30-Jun-2026", 100, {"sales": 120, "net_profit": 12}, "Yes")
    original = filing("ABC", "30-Jun-2026", 99, {"sales": 105, "net_profit": 11}, "Yes")
    original["creation_Date"] = "09-Aug-2026 12:00:00"
    seed(db, [
        revised, original,
        filing("ABC", "30-Jun-2026", 101, {"sales": 80, "net_profit": 8}, "No"),
        filing("ABC", "31-Mar-2026", 80, {"sales": 100, "net_profit": 10}),
        filing("ABC", "30-Jun-2025", 50, {"sales": 60, "net_profit": 6}),
    ])
    targets = FeedSyncService(db).select_target_quarters("ABC")
    assert targets["latest"][0].seq_number == "100"
    analysis = FinancialAnalysisService(db).compare_latest_results("ABC")
    assert analysis["basis"] == "Consolidated"
    assert analysis["qoq"]["sales"]["growth_percent"] == 20
    assert analysis["yoy"]["sales"]["growth_percent"] == 100
    db.close()


def test_month_end_shift():
    db = make_db()
    seed(db, [
        filing("ABC", "30-JUN-2026", 10, {"sales": 400, "net_profit": 60}),
        filing("ABC", "31-MAR-2026", 11, {"sales": 300, "net_profit": 50}),
        filing("ABC", "30-JUN-2025", 12, {"sales": 350, "net_profit": 55}),
    ])

    targets = FeedSyncService(db).select_target_quarters("ABC")
    assert targets["previous"][2].strftime("%d-%b-%Y") == "31-Mar-2026"

    analysis = FinancialAnalysisService(db).compare_latest_results("ABC")
    assert analysis["periods"]["previous"]["to"] == "31-Mar-2026"

    db.close()


def test_no_approximate_yoy():
    db = make_db()
    seed(db, [
        filing("ABC", "30-SEP-2026", 20, {"sales": 400, "net_profit": 60}),
        filing("ABC", "30-JUN-2026", 21, {"sales": 300, "net_profit": 50}),
    ])

    with patch.object(
        FinancialAnalysisService,
        "_yoy_historical_lookup",
        return_value=None,
    ):
        analysis = FinancialAnalysisService(db).compare_latest_results("ABC")

    assert analysis["qoq"] != {}
    assert analysis["yoy"] == {}
    assert analysis["yoy_search_exhausted"] is True
    assert "30-Sep-2025" in analysis["yoy_search_reason"]

    db.close()


class FakeFeed:
    """Feed with two pages. Page 1 inserts a new record each fetch."""

    def __init__(self):
        self.calls = []
        self.inserted = 0

    def get_integrated_financial_results(self, index="equities", page=1, size=100):
        self.calls.append(page)

        base = [
            {
                "seq_Id": str((page - 1) * 100 + i),
                "symbol": "ABC",
                "cmName": "ABC Limited",
                "creation_Date": "10-Aug-2026 12:00:00",
                "qe_Date": "30-SEP-2026",
                "consolidated": "Consolidated",
                "xbrl": None,
            }
            for i in range(1, 4)
        ]

        if page == 1:
            self.inserted += 1
            base = [{
                "seq_Id": f"new{self.inserted}",
                "symbol": "NEW",
                "cmName": "NEW Limited",
                "creation_Date": "11-Aug-2026 12:00:00",
                "qe_Date": "30-SEP-2026",
                "consolidated": "Consolidated",
                "xbrl": None,
            }] + base

        return {"data": base, "totalCount": 1500, "size": size, "page": page}


def test_full_sync_reads_oldest_page_first():
    db = make_db()
    feed = FakeFeed()

    summary = FeedSyncService(db, nse_service=feed).sync_metadata(
        max_pages=10, delay=0, progress_every=100,
    )

    # Page 1 is fetched once to read totalCount, then pages are read
    # newest-last: 2, 1.
    assert feed.calls == [1, 2, 1]
    assert summary["pages"] == 2
    assert summary["created"] == 7
    assert summary["stopped_reason"] == "completed"

    db.close()


def test_cumulative_quarter_derivation():
    cumulative = {
        "sales": 1000.0,
        "net_profit": 100.0,
        "basic_eps": 10.0,
        "currency": "INR",
    }
    previous = {"sales": 400.0, "net_profit": 40.0, "basic_eps": 4.0}

    quarter = FeedSyncService._subtract_quarters(cumulative, previous)

    assert quarter["sales"] == 600.0
    assert quarter["net_profit"] == 60.0
    assert "basic_eps" not in quarter
    assert quarter.get("mislabelled_cumulative") is None


def test_low_growth_does_not_reclassify_half_year():
    # A sharp Q2 decline is possible. Never infer duration from sales.
    cumulative = {
        "sales": 410.0,
        "net_profit": 41.0,
        "basic_eps": 4.1,
        "currency": "INR",
    }
    previous = {"sales": 400.0, "net_profit": 40.0, "basic_eps": 4.0}

    quarter = FeedSyncService._subtract_quarters(cumulative, previous)

    assert quarter["sales"] == 10.0
    assert quarter["net_profit"] == 1.0


def test_cumulative_xbrl_period_is_flagged():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <root xmlns:x="http://www.sebi.gov.in/xbrl/2026-01-31"
          xmlns:xbrli="http://www.xbrl.org/2003/instance">
      <context id="H">
        <period><startDate>2026-04-01</startDate><endDate>2026-09-30</endDate></period>
      </context>
      <unit id="INR"><measure>iso4217:INR</measure></unit>
      <x:RevenueFromOperations contextRef="H" unitRef="INR">19000000000</x:RevenueFromOperations>
      <x:ProfitLossForPeriod contextRef="H" unitRef="INR">1800000000</x:ProfitLossForPeriod>
    </root>
    """

    parser = XBRLParser()
    data = parser.extract_financial_data(
        parser.parse(xml),
        expected_from="01-Jul-2026",
        expected_to="30-Sep-2026",
        allow_cumulative=True,
    )

    assert data["sales"] == 1900.0
    assert data["net_profit"] == 180.0
    assert data["is_cumulative"] is True
    assert data["period_from"] == "2026-04-01"
    assert data["period_to"] == "2026-09-30"


def test_bank_xbrl_tags():
    xml = """
    <root xmlns:x="urn:test">
      <context id="Q">
        <period><startDate>2026-07-01</startDate><endDate>2026-09-30</endDate></period>
      </context>
      <context id="A">
        <period><startDate>2025-10-01</startDate><endDate>2026-09-30</endDate></period>
      </context>
      <unit id="INR"><measure>iso4217:INR</measure></unit>
      <unit id="EPS"><measure>iso4217:INRPerShare</measure></unit>
      <x:InterestEarned contextRef="Q" unitRef="INR">905753300000</x:InterestEarned>
      <x:Income contextRef="Q" unitRef="INR">1331103600000</x:Income>
      <x:Income contextRef="A" unitRef="INR">5000000000000</x:Income>
      <x:ProfitLossForThePeriod contextRef="Q" unitRef="INR">203826900000</x:ProfitLossForThePeriod>
      <x:ProfitLossForThePeriod contextRef="A" unitRef="INR">800000000000</x:ProfitLossForThePeriod>
      <x:OperatingProfitBeforeProvisionAndContingencies
          contextRef="Q" unitRef="INR">309960000000</x:OperatingProfitBeforeProvisionAndContingencies>
      <x:BasicEarningsPerShareBeforeExtraordinaryItems
          contextRef="Q" unitRef="EPS">12.5</x:BasicEarningsPerShareBeforeExtraordinaryItems>
    </root>
    """

    data = XBRLParser().extract_financial_data(
        XBRLParser().parse(xml),
        expected_from="01-Jul-2026",
        expected_to="30-Sep-2026",
    )

    assert data["sales"] == 133110.36
    assert data["total_income"] == 133110.36
    assert data["interest_earned"] == 90575.33
    assert data["net_profit"] == 20382.69
    assert data["operating_profit"] == 30996.0
    assert data["basic_eps"] == 12.5
    assert data["unit"] == "crore"


if __name__ == "__main__":
    test_target_quarters_and_basis()
    test_month_end_shift()
    test_no_approximate_yoy()
    test_full_sync_reads_oldest_page_first()
    test_cumulative_quarter_derivation()
    test_low_growth_does_not_reclassify_half_year()
    test_cumulative_xbrl_period_is_flagged()
    test_bank_xbrl_tags()
    print("ALL FEED SYNC TESTS PASSED")


def test_precision_survives_storage_until_comparison():
    parser = XBRLParser()
    root = parser.parse("""
    <root>
      <context id="Q"><period><startDate>2026-07-01</startDate>
        <endDate>2026-09-30</endDate></period></context>
      <unit id="INR"><measure>iso4217:INR</measure></unit>
      <RevenueFromOperations contextRef="Q" unitRef="INR">2381554000</RevenueFromOperations>
      <ProfitLossForPeriod contextRef="Q" unitRef="INR">136400000</ProfitLossForPeriod>
      <ProfitBeforeTax contextRef="Q" unitRef="INR">194562000</ProfitBeforeTax>
      <FinanceCosts contextRef="Q" unitRef="INR">41989000</FinanceCosts>
      <DepreciationDepletionAndAmortisationExpense contextRef="Q" unitRef="INR">53859000</DepreciationDepletionAndAmortisationExpense>
      <OtherIncome contextRef="Q" unitRef="INR">13148000</OtherIncome>
    </root>""")
    latest = parser.extract_financial_data(root, "2026-07-01", "2026-09-30")
    assert latest["sales"] == 238.1554
    assert latest["ebitda"] == 29.041
    with make_db() as db:
        seed(db, [
            filing("ABC", "30-Sep-2026", 1, latest),
            filing("ABC", "30-Jun-2026", 2, {"sales": 244.7203, "net_profit": 17.744}),
            filing("ABC", "30-Sep-2025", 3, {"sales": 230.7829, "net_profit": 17.3511}),
        ])
        report = FinancialAnalysisService(db).compare_latest_results("ABC", lookup_missing=False)
    assert report["latest"]["ebitda"] == 29.04
    assert report["latest"]["operating_profit"] == 27.73
    assert report["latest"]["opm"] == 11.64
    assert report["yoy"]["sales"] == {
        "latest": 238.16, "previous": 230.78, "growth_percent": 3.19,
    }
    assert report["qoq"]["net_profit"]["growth_percent"] == -23.13


def test_margin_change_and_cumulative_precision():
    quarter = FeedSyncService._subtract_quarters(
        {"sales": 20.2345, "net_profit": 4.5678},
        {"sales": 10.1111, "net_profit": 2.2222},
    )
    assert quarter["sales"] == 10.1234
    assert quarter["net_profit"] == 2.3456
    result = FinancialAnalysisService(None)._compare_metrics(
        {"opm": 11.644, "sales": 1.005}, {"opm": 13.236, "sales": 1}
    )
    assert result["opm"] == {"latest": 11.64, "previous": 13.24, "change": -1.59}
    assert result["sales"]["latest"] == 1.01


def test_parent_pat_is_separate_and_never_inferred():
    from app.services.telegram_service import TelegramService

    parser = XBRLParser()
    root = parser.parse("""
    <root>
      <context id="Q"><period><startDate>2026-07-01</startDate>
        <endDate>2026-09-30</endDate></period></context>
      <unit id="INR"><measure>iso4217:INR</measure></unit>
      <RevenueFromOperations contextRef="Q" unitRef="INR">15015300000</RevenueFromOperations>
      <ProfitLossForPeriod contextRef="Q" unitRef="INR">7247000000</ProfitLossForPeriod>
      <ProfitOrLossAttributableToOwnersOfParent contextRef="Q" unitRef="INR">7256500000</ProfitOrLossAttributableToOwnersOfParent>
    </root>""")
    latest = parser.extract_financial_data(root, "2026-07-01", "2026-09-30")
    compare = FinancialAnalysisService(None)._compare_metrics
    qoq = compare(latest, {"net_profit": 735.04, "parent_pat": 735.04})
    assert qoq["net_profit"]["growth_percent"] == -1.41
    assert qoq["parent_pat"]["growth_percent"] == -1.28
    yoy = compare(latest, {"net_profit": 471.339})
    assert "parent_pat" not in yoy
    message = TelegramService()._build_message("ABC", {
        "basis": "Consolidated", "latest": latest, "qoq": qoq, "yoy": yoy,
    }, {})
    assert "Total PAT (Net Profit): 724.70" in message
    assert "PAT attributable to parent owners: 725.65" in message
    assert "PAT attributable to parent owners: comparison unavailable" in message
