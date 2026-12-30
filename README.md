# Executive Data Assistant

A governed natural-language analytics app built with Python, DuckDB, Streamlit and an LLM (OpenAI or a local Ollama model). Non-technical leaders ask plain-English business questions and receive audited SQL, a results table and an automatic chart. Every question runs against a certified dbt mart, not raw tables.

All data is synthetic. This is a portfolio demo, not a production system.

## Key Capabilities

* **Governed data source:** The assistant queries one certified table, `mart_customer_health`, built and tested by the companion dbt project. The joins between subscriptions and support tickets happen in dbt, so the LLM never writes join logic.
* **Structured SQL output:** A Pydantic model forces the LLM to return a single `sql_query` field, which prevents conversational text from breaking execution.
* **Built-in guardrails:** The query must start with `SELECT`, runs on a read-only DuckDB connection (`read_only=True`) and uses `temperature=0`. An expandable SQL audit trail lets leaders verify every number.
* **Hybrid inference:** Choose OpenAI (`gpt-4o-mini`) or a local Ollama `llama3.2` model.
* **Exact-match caching:** Repeated questions within one hour return from Streamlit's cache (`@st.cache_data`, `ttl=3600`). It is not semantic caching: a reworded question is a cache miss.
* **Automatic charts:** A bar chart is drawn when the result has a category column and a numeric metric.
* **Golden-dataset evaluation:** `eval_sql.py` runs 5 verified questions against local Llama 3.2 and reports accuracy and latency.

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
        F -->|Cache Miss| G[LLM + Pydantic: Ollama or OpenAI]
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

5. **Run the evaluation (local Llama 3.2 required):**
   ```bash
   python eval_sql.py
   ```

On Streamlit Cloud the app seeds a small copy of the mart automatically if no database file exists.

## Example Prompts to Try

* *"What is the total ARR across all Active accounts?"*
* *"Compare average ticket resolution hours and CSAT scores between Active and Churned customers."*
* *"Which churned companies had Critical support tickets, and what was their MRR?"*
* *"Show total MRR by customer segment."*

## Current Limitations

* One prompt and one SQL query per question: no tools or multi-step loop yet.
* Guardrails are a read-only connection and a `SELECT` check: no table allowlist, row limit, timeout or refusal log yet.
* The evaluation has 5 questions and one model, and reports cost as a fixed `$0.00`.
* No token, dollar or latency logging.

## Scaling Roadmap

* **Agent workflow:** Add tools (query the mart, look up a metric definition, escalate), a plan-validate-run loop and step logging.
* **Guardrails:** Table allowlist, row limit and timeout, sensitive-column blocking and a refusal log.
* **Evaluation:** Grow the golden set to 30 to 50 questions, include refusal cases and run it in CI.
* **FinOps:** Log tokens, dollars and latency, and add a per-session budget cap.
* **Semantic layer:** Feed dbt `manifest.json` metric definitions into the prompt context.
* **Cloud warehouse:** Replace DuckDB with Snowflake or Databricks using read-only RBAC service accounts.
