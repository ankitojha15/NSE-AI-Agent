from app.database.database import SessionLocal
from app.services.feed_sync_service import FeedSyncService


def main():
    db = SessionLocal()

    try:
        service = FeedSyncService(db)
        summary = service.sync_metadata(max_pages=2, delay=0.1)

        print("\nSYNC SUMMARY:", summary)
        print("COVERAGE:", service.coverage())

    finally:
        db.close()


if __name__ == "__main__":
    main()
