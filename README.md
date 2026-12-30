# Executive Data Assistant

A governed natural-language analytics agent built with Python, DuckDB, Streamlit and an LLM (OpenAI or a local Ollama model). Non-technical leaders ask plain-English business questions and receive audited SQL, a results table and an automatic chart. Every question runs against a certified dbt mart, not raw tables, and every answer shows which tool was used and the steps taken.

All data is synthetic. This is a portfolio demo, not a production system.

## Key Capabilities

* **Governed data source:** The assistant queries one certified table, `mart_customer_health`, built and tested by the companion dbt project. The joins between subscriptions and support tickets happen in dbt, so the LLM never writes join logic.
* **Three tools:** `query_mart` (answer a data question), `lookup_metric` (answer "how is ARR defined?" from `metrics.yml`) and `escalate` (route personal-data requests, changes and unanswerable questions to a human).
* **Request screen:** rule-based checks run before any model call and escalate requests to change data, expose personal or contact details, or explore the database beyond the mart, each with a reason code (`destructive_request`, `personal_data_request`, `schema_probe`).
* **Agent loop:** route, draft SQL, validate, run, then check. The check has two parts: deterministic rules (right unit, company names when the question asks which companies, GROUP BY for comparisons) and a model review against the governed metric definitions. A failed check or SQL error gets one retry with the reviewer's feedback.
* **Governed metric definitions:** `metrics.yml` holds the definition, SQL pattern and usage notes for each metric, plus worked examples. It is part of the prompt and the source for `lookup_metric`.
* **Structured outputs:** Pydantic models force the LLM to return a route, a `sql_query` field or a check verdict, which prevents conversational text from breaking execution.
* **Step log:** every step (route, draft, validate, run, check) is shown in the app and appended to `agent_log.jsonl`.
* **Built-in guardrails:** The query must start with `SELECT`, be a single statement, avoid blocked keywords and name only allowlisted tables (`mart_customer_health`; other tables and table functions such as `read_csv` are refused). It runs on a read-only DuckDB connection, is cancelled after 10 seconds, and returns at most 100 rows. The model uses `temperature=0`. An expandable SQL audit trail lets leaders verify every number.
* **Column masking:** List columns under `masked_columns` in `metrics.yml` (or tick "Mask customer names" in the app) and their values become stable pseudonyms such as `Customer-3FA2` right after the query, before the screen or any model sees them.
* **Refusal log:** Every refused or blocked request (screen escalation, guardrail block, timeout) is appended to `refusal_log.jsonl` with a reason code, and the app sidebar shows the counts.
* **Certified template:** The share-of-top-N question shape ("what share of ARR comes from the top 5 customers?") is answered from a governed template, because the 3B local model could not write that query reliably. The model writes no SQL on that path.
* **Hybrid inference:** Choose OpenAI (`gpt-4o-mini`) or a local Ollama `llama3.2` model.
* **Exact-match caching:** Repeated questions within one hour return from Streamlit's cache (`@st.cache_data`, `ttl=3600`). It is not semantic caching: a reworded question is a cache miss.
* **Automatic charts:** A bar chart is drawn when the result has a category column and a numeric metric.
* **Golden-dataset evaluation:** `eval_sql.py` runs 10 verified questions against local Llama 3.2 and reports accuracy and latency, with two scores: exact-match (same rows and columns) and answer-contains (expected values present, extra columns allowed). On one run each, the single-prompt baseline scored 40% and the agent 90%. Run `python eval_sql.py --agent` for the agent. These are small samples from single runs, so read them as a range.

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
* One golden question still fails: "top churn reasons by lost ARR" (the model adds `LIMIT 1` even after a rule rejects it). The question is also vague, since "top" has no number. The certified template covers only the top-N share shape.
* The model's own check is weak: in the first demo run it passed 10 of 10 answers, including 3 wrong ones. The rule-based checks catch those patterns but are heuristics and will miss others. There is one retry, not a loop until success.
* The evaluation has 10 questions and one model, and reports cost as a fixed `$0.00`.
* No token, dollar or latency logging beyond per-step milliseconds.
* Each question takes up to 3 model calls (route, draft, check), so a local model is slower than the single-call baseline.

## Scaling Roadmap

* **Agent workflow:** Add a lineage tool and move from prompt-based routing to tool calling if the model supports it.
* **Guardrails:** Replace the pattern-based table check with a SQL parser, and block sensitive columns by policy instead of masking only on request.
* **Evaluation:** Grow the golden set to 30 to 50 questions, include refusal cases and run it in CI.
* **FinOps:** Log tokens, dollars and latency, and add a per-session budget cap.
* **Semantic layer:** Feed dbt `manifest.json` metric definitions into the prompt context.
* **Cloud warehouse:** Replace DuckDB with Snowflake or Databricks using read-only RBAC service accounts.
