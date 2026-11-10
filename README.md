# NSE AI Earnings Analysis Agent

Automated earnings analysis for NSE-listed companies.

The system reads NSE integrated filings, parses XBRL data, computes QoQ and YoY comparisons, generates an AI analysis, stores results in MySQL and Qdrant, and sends reports to Telegram.

## What it does

- Syncs the NSE company master.
- Syncs the full integrated-filing feed.
- Parses XBRL for general companies, banks, NBFCs and insurers.
- Computes exact QoQ and YoY comparisons.
- Builds a validated financial contract.
- Generates a structured AI analysis and score.
- Stores analysis in MySQL and Qdrant.
- Sends a Telegram notification.

## Data rules

- QoQ uses the immediately previous quarter.
- YoY uses the same quarter of the previous year.
- The system uses the same reporting basis for all three quarters.
- Consolidated data is preferred. Standalone data is the fallback.
- No approximate period is used. Missing data returns "not available" with a reason.
- When a Q2 filing publishes only Apr-Sep cumulative figures, the quarter is derived as H1 minus Q1. The row is marked `derived_from_cumulative`.
- When a filing labels a quarter-only value as Apr-Sep and the value is less than 1.2 times Q1, the value is used directly and marked `mislabelled_cumulative`.
- A cumulative period is never compared against a quarterly period.
- `growth_percent` is `null` when the previous value is zero or negative. The raw latest and previous values are still returned.
- `basis_mixed=true` means at least one comparison uses a different reporting basis. Treat those comparisons with care.

## Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Create `.env` with the required values:

```
DATABASE_URL=mysql+pymysql://user:password@host:3306/database
GROQ_API_KEY=...
GROQ_MODEL=...
CEREBRAS_API_KEY=...
CEREBRAS_MODEL=...
QDRANT_HOST=...
QDRANT_PORT=6333
QDRANT_API_KEY=...
QDRANT_COLLECTION_NAME=company_analyses
SCHEDULER_INTERVAL_MINUTES=10
SCHEDULER_MAX_PAGES=50
TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...
```

Apply database migrations:

```bash
python -m alembic upgrade head
```

## Sync commands

Full metadata sync. Run once. It reads about 31 pages of 1,000 filings, oldest page first.

```bash
python -m app.scripts.sync_feed --full
```

Daily incremental sync. It stops when it reaches known filings.

```bash
python -m app.scripts.sync_feed --incremental
```

Parse the three comparison quarters for every company.

```bash
python -m app.scripts.sync_feed --extract --workers 4 --delay 0.25
```

The prep is resumable. Run it again after a network error. Rows with complete quarter data are skipped. Use 3-4 workers. Higher values can trigger NSE rate limiting (HTTP 403).

Parse selected companies only.

```bash
python -m app.scripts.sync_feed --symbols HINDCOPPER,BEML,HDFCBANK,TCS --extract
```

Show coverage.

```bash
python -m app.scripts.sync_feed --report
```

## API

Start the API:

```bash
uvicorn app.main:app --reload
```

Endpoints:

- `GET /companies`
- `GET /companies/{symbol}/results`
- `GET /companies/{symbol}/comparison`
- `GET /companies/{symbol}/insights`
- `GET /companies/{symbol}/analysis`
- `GET /companies/search?q=...`

## Scheduler

Run the automated pipeline:

```bash
python -m app.scheduler.nse_scheduler
```

Check production configuration:

```bash
python -m app.scheduler.check_production
```

## Tests

```bash
python -m pytest -q --ignore=test_xbrl.py --ignore=test_parser.py --ignore=test_infy_xbrl.py
```

Most tests use in-memory databases and mocks. The three ignored files download live NSE files and can fail when NSE rate-limits requests (HTTP 403).
