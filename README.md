# NSE AI Earnings Analysis Agent

Automated earnings analysis for NSE-listed companies.

[Architecture diagram and code guide](docs/architecture.md)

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
- Sales size never determines period length. EPS is omitted from H1 subtraction because share counts can change.
- If the historical filing is missing or unusable, exact previous-quarter and prior-year columns in the latest XBRL can supply the comparison. The API lists these in `embedded_periods` and reports the source filing sequence.
- The scheduler checks NSE history for missing comparison periods. It retries missing periods on later runs.
- A cumulative period is never compared against a quarterly period.
- `growth_percent` is `null` when the previous value is zero or negative. The raw latest and previous values are still returned.
- `basis_mixed=true` flags a different reporting basis. The affected comparison is withheld. Automated reports require sales and net profit for all three periods on the same basis.
- Revised filings are ranked by publication time and numeric sequence, independent of insertion order.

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

## Get the latest comparisons

After migrations, run one automated pass for all symbols. This requires MySQL and NSE access. Only `DATABASE_URL` is required in the environment for this mode.

```bash
python -m app.scripts.compare_results > quarterly-results.json
```

For a smoke test, add `--limit 5` before the redirection. The limit applies to companies processed after feed sync. This command updates filing records and writes JSON to stdout. It skips AI, Qdrant and Telegram. A nonzero exit indicates a failed stage or no complete comparison.

Check `companies_success`, `companies_insufficient` and `companies_failed`. Each company has a status. Its `comparison` contains dates, filing IDs, latest metrics, QoQ, YoY and reasons for unavailable comparisons. A partial comparison stays visible. For a September 2026 filing, the expected comparison periods end in June 2026 and September 2025.

## Report quality checks

The scheduler uses the most recent completed quarter end in the NSE feed as its target. It checks NSE for newer results when a stored company filing is older. It also checks sales ratios above 100× in either direction against exact comparison columns in the latest filing. It never guesses a scaling factor. Unresolved ratios, different reporting periods and conflicting ISINs get `needs_review` and bypass AI, vector storage and Telegram. A symbol change with the same ISIN preserves the company ID when the old symbol is absent from the master.

Recheck a saved report offline with the latest quarter in that report as the reference. This preserves the original values and cannot download corrections or reconcile the company master.

```bash
python -m app.scripts.compare_results --audit quarterly-results.json > quarterly-results-reviewed.json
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

Configure the Telegram bot, chat, database and AI provider. Apply migrations before starting. The scheduler is a separate foreground process. Keep it running on an awake host. Running the API or comparison export does not turn on monitoring.

The first successful poll saves its start time in MySQL (`result_monitor.activated_ist`) and sends nothing. Subsequent polls check NSE every 10 minutes by default. Restarts preserve the original cutoff. The monitor uses the NSE broadcast timestamp in India time, never the date a row was imported.

- Only new originals for the most recently completed calendar quarter can start an alert. A pre-launch release remains silent even when revised or imported later.
- The monitor sends one report per symbol per quarter. A revision can replace a pending original on the same basis. A second reporting basis or revision after delivery does not generate an additional message.
- Incomplete or flagged comparisons stay silent. Pending results and failed sends are rechecked while they remain in the active reporting quarter and feed. Results published during downtime may be sent on restart within that window.
- A MySQL advisory lock prevents overlapping scheduler polls. Telegram delivery is recorded after confirmation. A crash or lost acknowledgment between sending and recording can still cause a repeat.
- Check `logs/nse_scheduler.log` for `MONITOR | baseline saved`, `AUTOMATED PIPELINE COMPLETED` and `TELEGRAM NOTIFY`. The manual sample sender is separate and intentionally sends saved results.

Start monitoring only when ready.

```bash
python -m app.scheduler.nse_scheduler
```

Check production configuration:

```bash
python -m app.scheduler.check_production
```

## Offline comparison tests

Run the focused suite with SQLite and mocked external services. Some other top-level scripts contact live services when imported.

```bash
python -m pip install pytest httpx
DATABASE_URL=sqlite:// python -m pytest -q test_report_quality.py test_quarter_reporting.py test_pipeline.py test_feed_sync.py test_correction_phase.py test_result_monitor.py
```
