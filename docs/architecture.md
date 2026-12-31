# NSE AI Earnings Analysis Agent

The agent is a Python application with three independently started entry points. They share service code and MySQL records. Only the scheduler monitors new filings continuously.

![NSE filings through comparison, analysis and delivery](architecture.svg)

## Where execution starts

| Entry point | What happens |
| --- | --- |
| [APScheduler](../app/scheduler/nse_scheduler.py) | Takes a MySQL advisory lock to prevent overlapping polls. Calls `PipelineService.run(new_results_only=True)` for the last completed calendar quarter. |
| [Comparison CLI](../app/scripts/compare_results.py) | Calls the pipeline in comparison-only mode. Updates MySQL, targets the latest quarter end found in the feed and writes JSON to stdout. Stops before AI, indexing and alerts. The separate `--audit` mode rechecks a saved report offline. |
| [FastAPI](../app/main.py) | Serves [company management](../app/api/company.py), [results, comparisons and insights](../app/api/results.py), and [analysis and search](../app/api/analysis.py). Starting the API leaves the scheduler off. |

**An analysis request can write to MySQL.** `GET /companies/{symbol}/analysis` runs the LangGraph workflow directly. It bypasses the scheduler's publication checks and does not index or send the result. `GET /companies/search` queries Qdrant, so an analysis saved through the API may be absent from search.

## How a filing becomes an alert

1. **Discover filings.** [PipelineService](../app/services/pipeline_service.py) syncs the company master and integrated filing metadata from [NSE](../app/services/nse_service.py). It defers XBRL parsing until a company has been selected.
2. **Select new releases.** The [monitor](../app/services/result_monitor.py) records the first successful poll's start time in India time and sends nothing. Later polls check the exchange broadcast time against that cutoff. A revision may replace a pending original on the same reporting basis. A revision alone cannot trigger an alert.
3. **Prepare three quarters.** [Feed sync](../app/services/feed_sync_service.py) selects the latest quarter, the immediately preceding quarter and the same quarter a year earlier. For September 2026, those are September 2026, June 2026 and September 2025. The [analysis service](../app/services/financial_analysis_service.py) can recover missing history. Exact comparative columns in the [XBRL](../app/services/xbrl_parser.py) can also supply missing periods.
4. **Check the numbers.** Use one reporting basis, preferring consolidated results. Require sales and net profit across all three periods. Missing data yields `insufficient_quarters`. An identity conflict, wrong period or unresolved sales anomaly can yield `needs_review`. Both stop automated analysis and delivery. The [quality rules](../app/services/report_quality.py) and pipeline determine these outcomes.
5. **Generate the report.** The pipeline builds a [validated financial contract](../app/services/financial_contract_service.py). It can reuse a completed structured analysis for an identical contract. Otherwise [LangGraph](../app/workflows/analysis_workflow.py) checks sufficiency, requests structured commentary, computes a deterministic 0–100 score and persists the result. The [AI service](../app/services/ai_analysis_service.py) calls Groq first and can try Cerebras once on rate or quota errors.
6. **Index and notify.** After persistence, the pipeline attempts [Qdrant indexing](../app/services/vector_service.py) with local hash embeddings, then [Telegram delivery](../app/services/telegram_service.py). An indexing failure leaves the analysis in MySQL and still allows delivery. Search can therefore lag behind MySQL.

## State and recovery

[SQLAlchemy](../app/database/database.py) connects to MySQL. [Alembic migrations](../alembic/versions/) define the schema.

| MySQL tables | Purpose |
| --- | --- |
| `companies`, `financial_results` | Company identity, filing history and extracted figures shared by the pipeline and API |
| `analysis_results` | Financial contract, analysis, score and provider information |
| `result_monitor`, `telegram_notifications` | Activation cutoff and confirmed deliveries used across restarts |

The monitor checks delivery history to suppress repeat alerts for a symbol and quarter. Pending results and failed sends can be retried while still in the active quarter and feed. A crash after Telegram accepts a message but before MySQL records it can cause a duplicate.

See the [README](../README.md) for setup, commands and offline tests.
