import os
import time
import streamlit as st
import duckdb
import pandas as pd
from pydantic import BaseModel
from openai import OpenAI

st.set_page_config(page_title="Executive Data Assistant", layout="centered")
st.title("📊 Executive Data Assistant")
st.caption("Ask plain-English questions powered by a governed dbt Customer Health Mart.")

# Auto-seed database in cloud environments where local .duckdb is gitignored
def init_cloud_db():
    if not os.path.exists("business_data.duckdb"):
        con = duckdb.connect("business_data.duckdb")
        con.execute("""
            CREATE TABLE mart_customer_health AS
            SELECT * FROM (VALUES
                (101, 'Acme Corp', 'Enterprise', 'North America', 15000, 180000, 'Active', 'None', 1, 0, 4.5, 5.0),
                (102, 'Globex Systems', 'Mid-Market', 'Europe', 6500, 78000, 'Churned', 'Pricing increase', 3, 1, 57.3, 1.67),
                (103, 'BrightPath Retail', 'SMB', 'North America', 1200, 14400, 'Active', 'None', 0, 0, NULL, NULL),
                (104, 'Vertex Logistics', 'Mid-Market', 'APAC', 5800, 69600, 'Churned', 'Missing feature', 2, 1, 66.0, 2.0),
                (105, 'Apex Health', 'Enterprise', 'North America', 18500, 222000, 'Active', 'None', 1, 0, 12.0, 5.0),
                (106, 'Summit Media', 'SMB', 'Europe', 950, 11400, 'Churned', 'Budget cuts', 1, 0, 60.0, 2.0)
            ) AS t(customer_id, company_name, segment, region, mrr, arr, account_status, churn_reason, total_tickets, critical_tickets, avg_resolution_hours, avg_csat_score)
        """)
        con.close()

init_cloud_db()

# Sidebar: Hybrid LLM & Governance Controls
st.sidebar.markdown("**Model & FinOps Layer**")
backend = st.sidebar.radio("Inference Backend", ["Cloud API (OpenAI)", "Local Ollama (llama3.2)"])
api_key = ""
if backend == "Cloud API (OpenAI)":
    api_key = st.sidebar.text_input("OpenAI API Key", type="password")
else:
    st.sidebar.success("Local Ollama (`llama3.2`) — $0 API cost.")

st.sidebar.caption("Exact-match query caching enabled (`TTL = 1 hr`).")
st.sidebar.divider()
st.sidebar.markdown("**Governance Layer**")
st.sidebar.info("Connected to `mart_customer_health` with Pydantic SQL enforcement & read-only DuckDB lock.")

class SQLResponse(BaseModel):
    sql_query: str

SCHEMA_CONTEXT = """
Table: mart_customer_health
Columns:
- customer_id (INTEGER)
- company_name (VARCHAR)
- segment (VARCHAR: 'Enterprise', 'Mid-Market', 'SMB')
- region (VARCHAR: 'North America', 'Europe', 'APAC')
- mrr (INTEGER)
- arr (INTEGER)
- account_status (VARCHAR: 'Active', 'Churned')
- churn_reason (VARCHAR)
- total_tickets (INTEGER)
- critical_tickets (INTEGER)
- avg_resolution_hours (FLOAT)
- avg_csat_score (FLOAT)
"""

@st.cache_data(ttl=3600, show_spinner=False)
def run_governed_query(user_question: str, selected_backend: str, key: str):
    if selected_backend == "Local Ollama (llama3.2)":
        client = OpenAI(base_url="http://localhost:11434/v1", api_key="ollama")
        model_name = "llama3.2"
    else:
        client = OpenAI(api_key=key)
        model_name = "gpt-4o-mini"

    prompt = f"Convert the question into a single valid DuckDB SELECT query using ONLY this schema:\n{SCHEMA_CONTEXT}"

    response = client.beta.chat.completions.parse(
        model=model_name,
        messages=[
            {"role": "system", "content": prompt},
            {"role": "user", "content": user_question}
        ],
        response_format=SQLResponse,
        temperature=0
    )

    sql_query = response.choices[0].message.parsed.sql_query.strip()

    if not sql_query.upper().lstrip().startswith("SELECT"):
        raise ValueError("Governance Guardrail Triggered: Only read-only SELECT queries are permitted.")

    con = duckdb.connect("business_data.duckdb", read_only=True)
    result_df = con.execute(sql_query).df()
    con.close()
    return sql_query, result_df

question = st.text_input("What would you like to know?", placeholder="e.g., Compare total ARR and critical tickets by account status")

if st.button("Run Analysis") and question:
    if backend == "Cloud API (OpenAI)" and not api_key:
        st.error("Please enter an OpenAI API key in the sidebar (or switch to Local Ollama if running locally).")
    else:
        start_time = time.time()
        try:
            with st.spinner("Running governed analysis..."):
                sql_query, result_df = run_governed_query(question.strip(), backend, api_key)
            elapsed = round(time.time() - start_time, 3)

            st.subheader("Results")
            st.caption(f"Completed in {elapsed}s (cached queries return in < 0.01s)")
            st.dataframe(result_df, use_container_width=True)

            cat_cols = result_df.select_dtypes(include=["object", "string", "category"]).columns.tolist()
            num_cols = result_df.select_dtypes(include=["number"]).columns.tolist()
            metric_cols = [c for c in num_cols if not c.lower().endswith("_id")]

            if len(result_df) > 1 and len(cat_cols) >= 1 and len(metric_cols) >= 1:
                st.subheader("Visual Summary")
                chart_df = result_df[[cat_cols[0]] + metric_cols].copy()
                st.bar_chart(chart_df, x=cat_cols[0], y=metric_cols)

            with st.expander("View Generated SQL (Governance & Audit Trail)"):
                st.code(sql_query, language="sql")
        except Exception as e:
            st.error(f"Execution blocked or failed: {e}")
