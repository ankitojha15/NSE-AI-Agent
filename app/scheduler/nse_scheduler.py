"""
Scheduler entry point for the fully automated NSE pipeline.

Checks for newly broadcast results on startup and then every
configured interval. Configuration lives in the existing
application settings (SCHEDULER_INTERVAL_MINUTES and
SCHEDULER_MAX_PAGES).

Standalone execution:

    python -m app.scheduler.nse_scheduler
"""

from apscheduler.schedulers.blocking import BlockingScheduler
from sqlalchemy import inspect

from app.core.config import settings
from app.database.database import SessionLocal, engine
from app.services.pipeline_service import PipelineService
from app.utils.logger import logger


def run_automated_pipeline():
    """Hold a connection-scoped MySQL lock across internal pipeline commits."""
    if engine.dialect.name != "mysql":
        return _poll()
    with engine.connect() as lock:
        if lock.exec_driver_sql("SELECT GET_LOCK('nse_quarterly_monitor', 0)").scalar() != 1:
            logger.warning("MONITOR | another poll is already running")
            return
        try:
            return _poll()
        finally:
            lock.exec_driver_sql("SELECT RELEASE_LOCK('nse_quarterly_monitor')")


def _poll():

    db = SessionLocal()

    try:
        logger.info("AUTOMATED PIPELINE STARTED")

        pipeline = PipelineService(db)

        summary = pipeline.run(max_pages=settings.SCHEDULER_MAX_PAGES, new_results_only=True)

        logger.info(
            "AUTOMATED PIPELINE COMPLETED | "
            "success: %s | "
            "companies: success=%s insufficient=%s review=%s failed=%s | "
            "duration: %ss",
            summary["success"],
            summary["companies_success"],
            summary["companies_insufficient"],
            summary["companies_review"],
            summary["companies_failed"],
            summary["duration_seconds"],
        )

        print(
            f"PIPELINE COMPLETE | "
            f"success={summary['success']} | "
            f"companies: "
            f"success={summary['companies_success']} "
            f"insufficient={summary['companies_insufficient']} "
            f"review={summary['companies_review']} "
            f"failed={summary['companies_failed']} | "
            f"duration={summary['duration_seconds']}s"
        )

    except Exception:
        logger.exception("AUTOMATED PIPELINE FAILED")
        print("PIPELINE FAILED")

    finally:
        db.close()


def start_scheduler():
    """Start the blocking interval scheduler."""

    if not settings.TELEGRAM_BOT_TOKEN or not settings.TELEGRAM_CHAT_ID:
        raise RuntimeError("Configure the Telegram bot and chat before starting monitoring.")
    if not inspect(engine).has_table("result_monitor"):
        raise RuntimeError("Run python -m alembic upgrade head before starting monitoring.")
    if settings.SCHEDULER_INTERVAL_MINUTES < 1 or settings.SCHEDULER_MAX_PAGES < 1:
        raise ValueError("The polling interval and page limit must be positive.")
    scheduler = BlockingScheduler()

    scheduler.add_job(
        run_automated_pipeline,
        "interval",
        minutes=settings.SCHEDULER_INTERVAL_MINUTES,
        max_instances=1,
        coalesce=True,
    )

    print("NSE Scheduler Started")
    logger.info("NSE Scheduler Started")

    run_automated_pipeline()

    scheduler.start()


if __name__ == "__main__":
    start_scheduler()