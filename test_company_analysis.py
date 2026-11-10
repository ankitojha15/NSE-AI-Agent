from app.database.database import SessionLocal
from app.services.financial_analysis_service import FinancialAnalysisService


def main():
    db = SessionLocal()

    try:
        service = FinancialAnalysisService(db)
        analysis = service.compare_latest_results("TCS")

        print("\n==============================")
        print("TCS FINANCIAL ANALYSIS")
        print("==============================")
        print("Basis:", analysis.get("basis"))
        print("Periods:", analysis.get("periods"))
        print("QoQ metrics:", len(analysis.get("qoq") or {}))
        print("YoY metrics:", len(analysis.get("yoy") or {}))
        print("Latest:", analysis.get("latest"))

    finally:
        db.close()


if __name__ == "__main__":
    main()
