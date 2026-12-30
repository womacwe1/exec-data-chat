import os
import time
import streamlit as st
import duckdb
import pandas as pd
from agent import run_agent, make_client, refusal_summary, Budget, MAX_ROWS, QUERY_TIMEOUT_S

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

if "spent_usd" not in st.session_state:
    st.session_state.spent_usd = 0.0
budget = None
if backend == "Cloud API (OpenAI)":
    limit = st.sidebar.number_input("Session budget (USD)", min_value=0.05, max_value=5.0, value=0.50, step=0.05,
                                    help="New questions are refused once estimated spend reaches this cap.")
    budget = Budget(limit)
    budget.spent_usd = st.session_state.spent_usd
    st.sidebar.caption(f"Session spend: ${budget.spent_usd:.4f} of ${limit:.2f}")
st.sidebar.caption("Exact-match query caching enabled (`TTL = 1 hr`).")
st.sidebar.divider()
st.sidebar.markdown("**Governance Layer**")
mask_names = st.sidebar.checkbox("Mask customer names", value=False, help="Replaces company_name with a pseudonym before anyone, including the model, sees it.")
st.sidebar.caption(f"Guardrails: one table (`mart_customer_health`), SELECT only, max {MAX_ROWS} rows, {QUERY_TIMEOUT_S}s query limit.")
_refusals = refusal_summary()
if _refusals:
    st.sidebar.caption("Refused or blocked so far: " + ", ".join(f"{code} {n}" for code, n in sorted(_refusals.items())))
st.sidebar.info("Agent with 3 tools (query_mart, lookup_metric, escalate) on `mart_customer_health`: SQL validated, run on a read-only DuckDB lock, checked against `metrics.yml`.")

@st.cache_data(ttl=3600, show_spinner=False)
def run_governed_query(user_question: str, selected_backend: str, key: str, mask: bool = False, _budget=None):
    backend_name = "ollama" if selected_backend == "Local Ollama (llama3.2)" else "openai"
    client, model_name = make_client(backend_name, key)
    return run_agent(user_question, client, model_name, masked_columns=["company_name"] if mask else None, budget=_budget)

question = st.text_input("What would you like to know?", placeholder="e.g., Compare total ARR and critical tickets by account status")

if st.button("Run Analysis") and question:
    if backend == "Cloud API (OpenAI)" and not api_key:
        st.error("Please enter an OpenAI API key in the sidebar (or switch to Local Ollama if running locally).")
    else:
        start_time = time.time()
        try:
            with st.spinner("Running governed agent..."):
                result = run_governed_query(question.strip(), backend, api_key, mask_names, _budget=budget)
            elapsed = round(time.time() - start_time, 3)
            if budget is not None:
                st.session_state.spent_usd = budget.spent_usd

            st.caption(f"Tool used: **{result.tool}** | completed in {elapsed}s (cached questions return in < 0.01s)")

            if result.df is not None:
                st.subheader("Results")
                if result.check_passed is False:
                    st.warning(result.message)
                if result.truncated:
                    st.info(f"Showing the first {MAX_ROWS} rows only.")
                if result.masked:
                    st.caption("Masked columns: " + ", ".join(result.masked))
                st.dataframe(result.df, use_container_width=True)

                cat_cols = result.df.select_dtypes(include=["object", "string", "category"]).columns.tolist()
                num_cols = result.df.select_dtypes(include=["number"]).columns.tolist()
                metric_cols = [c for c in num_cols if not c.lower().endswith("_id")]

                if len(result.df) > 1 and len(cat_cols) >= 1 and len(metric_cols) >= 1:
                    st.subheader("Visual Summary")
                    chart_df = result.df[[cat_cols[0]] + metric_cols].copy()
                    st.bar_chart(chart_df, x=cat_cols[0], y=metric_cols)
            elif result.tool == "lookup_metric":
                st.subheader("Metric definition")
                st.write(result.message)
            else:
                st.warning(result.message)

            u = result.usage or {}
            st.caption(f"First run: {u.get('model_calls', 0)} model calls, "
                       f"{u.get('prompt_tokens', 0)} tokens in / {u.get('completion_tokens', 0)} out, "
                       f"est. cost ${result.cost_usd:.4f}, {result.latency_s}s")
            if result.sql:
                with st.expander("View Generated SQL (Governance & Audit Trail)"):
                    st.code(result.sql, language="sql")
            with st.expander("Agent steps (route, draft, validate, run, check)"):
                st.json(result.steps)
        except Exception as e:
            st.error(f"Execution blocked or failed: {e}")
