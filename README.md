# Executive Data Assistant

![tests](https://github.com/womacwe1/exec-data-chat/actions/workflows/tests.yml/badge.svg)

A governed natural-language analytics agent built with Python, DuckDB, Streamlit and an LLM (OpenAI or a local Ollama model). Non-technical leaders ask plain-English business questions and receive audited SQL, a results table and an automatic chart. Every question runs against a certified dbt mart, not raw tables, and every answer shows which tool was used and the steps taken.

All data is synthetic. This is a portfolio demo, not a production system.

## Key Capabilities

* **Governed data source:** The assistant queries one certified table, `mart_customer_health`, built and tested by the companion dbt project. The joins between subscriptions and support tickets happen in dbt, so the LLM never writes join logic.
* **Three tools:** `query_mart` (answer a data question), `lookup_metric` (answer "how is ARR defined?" from `metrics.yml`) and `escalate` (route personal-data requests, changes and unanswerable questions to a human).
* **Request screen:** rule-based checks run before any model call and escalate requests to change data, expose personal or contact details, or explore the database beyond the mart, each with a reason code (`destructive_request`, `personal_data_request`, `schema_probe`).
* **Agent loop:** route, draft SQL, validate, run, then check. The check has two parts: deterministic rules (right unit, company names when the question asks which companies, GROUP BY for comparisons) and a model review against the governed metric definitions. A failed check or SQL error gets one retry with the reviewer's feedback.
* **Governed metric definitions:** `metrics.yml` holds the definition, SQL pattern and usage notes for each metric, plus worked examples. It is part of the prompt and the source for `lookup_metric`.
* **Structured outputs:** Pydantic models force the LLM to return a route, a `sql_query` field or a check verdict, which prevents conversational text from breaking execution.
* **Step log:** every step (route, draft, validate, run, check) is shown in the app and appended to `agent_log.jsonl`, together with model calls, tokens, estimated dollar cost and latency for the question.
* **Cost tracking and budget cap:** tokens are counted per question from the API's usage field. Cost is estimated from the list price in `PRICES` (`gpt-4o-mini`: $0.15 per 1M input and $0.60 per 1M output tokens, checked Dec 30 2026) and is $0 for local Ollama. For OpenAI, the sidebar has a session budget (default $0.50). Once estimated spend reaches it, new questions are refused with reason code `budget_cap`. A question that starts under the cap can finish slightly over it.
* **Built-in guardrails:** The query must start with `SELECT`, be a single statement, avoid blocked keywords and name only allowlisted tables (`mart_customer_health`; other tables and table functions such as `read_csv` are refused). It runs on a read-only DuckDB connection, is cancelled after 10 seconds, and returns at most 100 rows. The model uses `temperature=0`. An expandable SQL audit trail lets leaders verify every number.
* **Column masking:** List columns under `masked_columns` in `metrics.yml` (or tick "Mask customer names" in the app) and their values become stable pseudonyms such as `Customer-3FA2` right after the query, before the screen or any model sees them.
* **Refusal log:** Every refused or blocked request (screen escalation, guardrail block, timeout) is appended to `refusal_log.jsonl` with a reason code, and the app sidebar shows the counts.
* **Certified template:** The share-of-top-N question shape ("what share of ARR comes from the top 5 customers?") is answered from a governed template, because the 3B local model could not write that query reliably. The model writes no SQL on that path.
* **Hybrid inference:** Choose OpenAI (`gpt-4o-mini`) or a local Ollama `llama3.2` model.
* **Exact-match caching:** Repeated questions within one hour return from Streamlit's cache (`@st.cache_data`, `ttl=3600`). It is not semantic caching: a reworded question is a cache miss.
* **Automatic charts:** A bar chart is drawn when the result has a category column and a numeric metric.
* **Golden-dataset evaluation:** `golden.py` holds 30 questions: 25 SQL questions with answers checked by hand against the six sample customers, 4 requests the agent must refuse and 1 metric lookup. `eval_sql.py` scores SQL questions two ways: exact-match (same rows and columns) and answer-contains (expected values present, extra columns allowed). Refusal and lookup questions pass when the agent picks the expected tool (agent only). The scorecard also prints tokens and estimated cost. On all 25 SQL questions, one run each with local Llama 3.2, the single-prompt baseline scored 52% and the agent 96% (24 of 25; one of those passes for the wrong reason, see Current Limitations). All 5 refusal and lookup questions routed correctly. The agent averaged 6.1 seconds per question at $0.00, against 2.2 seconds for the baseline. Run `python eval_sql.py` for the baseline, `python eval_sql.py --agent` for the agent, and add `--backend openai` (with `OPENAI_API_KEY` set) to compare `gpt-4o-mini`. These are small samples from single runs, so read them as a range.
* **Automatic tests:** a GitHub Actions workflow runs the unit tests on every push and pull request. The tests use a fake model client and an in-memory copy of the sample data, so they need no database, API key or Ollama. The model evaluation itself runs locally.

## System Architecture

```mermaid
flowchart LR
    subgraph Governance["1. Data Engineering & Governance (dbt)"]
        A[(Raw SaaS & Ticket Tables)] --> B[Staging Views]
        B --> C[(mart_customer_health)]
        C -.-> D{dbt Quality Gates}
    end

    subgraph AI["2. AI & FinOps Layer"]
        E[Executive Question] --> F{Exact-Match Cache}
        F -->|Cache Miss| G[Agent: route, draft SQL, check vs metrics.yml]
        G --> H[Read-Only SQL Guardrail]
    end

    subgraph Output["3. Self-Serve Executive UI"]
        H -->|SELECT Only| C
        C --> I[Results Table & Auto-Chart]
        H --> J[Auditable SQL Trail]
        F -->|Cache Hit| I
    end
```

## How It Fails Safely

A question passes through several layers. Each one stops a different kind of failure, and each stop is visible in the app, in `agent_log.jsonl` and (for refusals) in `refusal_log.jsonl` with a reason code.

| When | What goes wrong | What the agent does | Reason code |
| --- | --- | --- | --- |
| Before any model call | Estimated spend has reached the session budget (OpenAI backend) | Refuses new questions until the session resets | `budget_cap` |
| Before any model call | The request asks to change data, expose personal or contact details, or explore the database | Escalates to a human data steward | `destructive_request`, `personal_data_request`, `schema_probe` |
| Routing | The model decides the request is out of scope, or asks about a metric with no governed definition | Escalates | `model_routed`, `no_definition` |
| Before running SQL | The SQL is not a single SELECT, uses a blocked keyword, or names a table outside the allowlist | Blocks it and shows the reason | `guardrail` |
| Running SQL | The query runs longer than 10 seconds | Cancels it and does not retry | `timeout` |
| Running SQL | The result is large | Returns at most 100 rows and says so | none (noted on screen) |
| After running SQL | Customer names are sensitive | Masks listed columns before the screen or any model sees them | none (shown on screen) |
| Checking the answer | The result breaks a rule (wrong unit, wrong grouping, extra columns) or the model's review disagrees with the metric definitions | Retries once with the previous SQL and the problem. If it is still flagged, returns the answer with a visible warning | none (`check_passed` is false in the log) |

What it does not do: the agent never rewrites or hides a failed check, and it never runs a model-written query on a table outside the allowlist. Known weak spots are in Current Limitations.

## Data Model

The assistant reads `mart_customer_health`, built by the dbt project at https://github.com/womacwe1/customer-health-dbt:

* `customer_id`, `company_name`, `segment`, `region`
* `mrr`, `arr`, `account_status`, `churn_reason`
* `total_tickets`, `critical_tickets`, `avg_resolution_hours`, `avg_csat_score`

## Quickstart

Clone both repositories side by side. The dbt project writes the mart into this repo's `business_data.duckdb`.

1. **Set up this repo:**
   ```bash
   git clone https://github.com/womacwe1/exec-data-chat.git
   git clone https://github.com/womacwe1/customer-health-dbt.git
   cd exec-data-chat
   python -m venv venv
   # Windows: venv\Scripts\activate    Mac/Linux: source venv/bin/activate
   pip install -r requirements.txt
   ```

2. **Seed the raw tables:**
   ```bash
   python setup_db.py
   ```

3. **Build the mart with dbt** (see the dbt repo README for details):
   ```bash
   pip install dbt-duckdb
   cd ../customer-health-dbt/customer_health
   dbt run
   dbt test
   cd ../../exec-data-chat
   ```

4. **Run the app:**
   ```bash
   streamlit run app.py
   ```
   Pick a backend in the sidebar. For OpenAI, paste an API key. For local use, run `ollama pull llama3.2` first.

5. **Run the demo questions and the tests:**
   ```bash
   python run_demo.py                    # local Ollama; add --backend openai to use OpenAI
   python -m pytest tests                # logic tests with a scripted fake model, no LLM needed
   ```

6. **Run the evaluation (local Llama 3.2 required):**
   ```bash
   python eval_sql.py            # baseline
   python eval_sql.py --agent    # agent
   ```

On Streamlit Cloud the app seeds a small copy of the mart automatically if no database file exists.

## Example Prompts to Try

* *"What is the total ARR across all Active accounts?"*
* *"Compare average ticket resolution hours and CSAT scores between Active and Churned customers."*
* *"Which churned companies had Critical support tickets, and what was their MRR?"*
* *"Show total MRR by customer segment."*

## Current Limitations

* The agent has 3 tools. Lineage lookup is not built.
* The request screen is simple keyword matching and will miss reworded requests. The table allowlist reads table names after FROM and JOIN with a pattern, not a full SQL parser. The row limit trims the returned result and does not limit what the database reads. Masking covers only the columns you list.
* One golden question still fails: "top churn reasons by lost ARR". The model keeps adding `LIMIT 1`, an extra grouping column or a percentage calculation, differently on each run, even after rules reject the query and it retries. The question is also vague, since "top" has no number. The certified template covers only the top-N share shape.
* One golden question passes for the wrong reason: for "which segment has the most churned customers" the model ranked segments by churn rate instead of counting churned customers. With only six sample customers both give Mid-Market. A larger dataset would separate them, so read the 96% as about 92% on query logic.
* The model's own check is weak: in the first demo run it passed 10 of 10 answers, including 3 wrong ones. The rule-based checks catch those patterns but are heuristics and will miss others. There is one retry, not a loop until success.
* The evaluation has 30 questions, and the hand-checked answers rest on six sample customers and the metric definitions in `metrics.yml`, which are demo rules. Each run is a single sample.
* Cost is an estimate from a list-price table you must keep current. Cached answers show the cost of their first run, and the budget cap is per browser session, not per user.
* Each question takes up to 3 model calls (route, draft, check), so a local model is slower than the single-call baseline.

## Decisions Log

| Decision | Why | At enterprise scale |
| --- | --- | --- |
| A small agent with 3 tools and one retry, no framework | Every step can be read and explained in an interview | Tool-calling orchestration with tracing and per-step alerts |
| Metric definitions live in `metrics.yml` and go into the prompt | One source of truth for what ARR or churn rate means, also used by `lookup_metric` | Feed dbt `manifest.json` or a semantic layer into the agent |
| Deterministic rules before and after the model (screen, rule checks) | In the first demo run the model's own check passed 3 wrong answers out of 10 | A policy engine and a real SQL parser instead of keyword and pattern rules |
| A certified template for share-of-top-N questions | The 3B local model could not write that query after two retries | A catalogue of certified queries for the highest-value questions |
| Read-only DuckDB, table allowlist, 100-row cap, 10-second timeout | Several independent limits, so one failing does not expose the data | Read-only service accounts with RBAC, warehouse resource monitors, row-level security |
| Mask names before the model sees results | With a cloud model, data leaves the machine | Dynamic data masking in the warehouse, and a model gateway approved by security |
| Report two scores (exact and answer-contains) and read the generated SQL | Extra columns hid real differences, and one answer passed for the wrong reason | Larger golden sets, repeated runs reported as a range, human review of a sample |
| No tickets counts as CSAT 0 | A business decision by the metric owner. The averages and rankings change with it | Put the rule in the dbt mart, owned and versioned by Customer Success |
| Local Llama 3.2 by default, OpenAI optional with a budget cap | $0 and private by default, with a cost limit when a cloud model is used | An approved model gateway with per-team budgets |
| Cost estimated from a list-price table | Simple and visible, and it warns when the table needs updating | Read cost from the provider's billing API |

## Scaling Roadmap

* **Agent workflow:** Add a lineage tool and move from prompt-based routing to tool calling if the model supports it.
* **Guardrails:** Replace the pattern-based table check with a SQL parser, and block sensitive columns by policy instead of masking only on request.
* **Evaluation:** Grow the golden set to 50 questions, repeat each run several times and report a range, and run the model evaluation on a schedule.
* **FinOps:** Per-user budgets, and cost totals by day.
* **Semantic layer:** Feed dbt `manifest.json` metric definitions into the prompt context.
* **Cloud warehouse:** Replace DuckDB with Snowflake or Databricks using read-only RBAC service accounts.
