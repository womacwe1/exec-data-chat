import sys
import time
import duckdb
import pandas as pd
from pydantic import BaseModel
from openai import OpenAI
from agent import run_agent
from scoring import score_rows
from golden import GOLDEN_DATASET

# python eval_sql.py          -> baseline: one prompt, one SQL query
# python eval_sql.py --agent  -> the agent (routing, metric definitions, definition check)
USE_AGENT = "--agent" in sys.argv

# 1. Enforce structured SQL output (prevents conversational chatter from breaking execution)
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

# 2. Golden Dataset lives in golden.py

client = OpenAI(base_url="http://localhost:11434/v1", api_key="ollama")
con = duckdb.connect("business_data.duckdb", read_only=True)

results = []

print(f"Running Golden Dataset Evaluation against local Llama 3.2 ({'agent' if USE_AGENT else 'baseline'})...\n")

for test in GOLDEN_DATASET:
    start_time = time.time()
    
    if USE_AGENT:
        agent_result = run_agent(test["question"], client, "llama3.2")
        generated_sql = agent_result.sql or ""
        latency = round(time.time() - start_time, 2)
    else:
        # Generate SQL with Pydantic schema enforcement
        response = client.beta.chat.completions.parse(
            model="llama3.2",
            messages=[
                {"role": "system", "content": f"Convert the question into a single DuckDB SELECT query using ONLY this schema:\n{SCHEMA_CONTEXT}"},
                {"role": "user", "content": test["question"]}
            ],
            response_format=SQLResponse,
            temperature=0
        )
        latency = round(time.time() - start_time, 2)
        generated_sql = response.choices[0].message.parsed.sql_query.strip()

    # Compare the full actual result with the expected ground-truth result
    try:
        expected_rows = con.execute(test["expected_sql"]).fetchall()
        actual_rows = con.execute(generated_sql).fetchall()
        level = score_rows(expected_rows, actual_rows, ordered=test.get("ordered", False))
        if level == "exact":
            status = "PASS"
        elif level == "contains":
            status = f"PASS (extra columns; expected {expected_rows[:1]}, got {actual_rows[:1]})"
        else:
            status = f"FAIL (Expected {expected_rows[:3]}, Got {actual_rows[:3]})"
    except Exception as e:
        level = "fail"
        status = f"SQL ERROR: {e}"

    results.append({
        "id": test["id"],
        "exact": level == "exact",
        "contains": level in ("exact", "contains"),
        "latency_sec": latency,
    })
    print(f"[{test['id']}] {status} | Latency: {latency}s")
    print(f"   Q: {test['question']}")
    print(f"   Generated SQL: {generated_sql}\n")

con.close()

# 3. Print Executive Governance & FinOps Scorecard
eval_df = pd.DataFrame(results)
exact_acc = round(eval_df["exact"].mean() * 100, 1)
contains_acc = round(eval_df["contains"].mean() * 100, 1)
avg_latency = round(eval_df["latency_sec"].mean(), 2)
mode = "agent" if USE_AGENT else "baseline"

print("=" * 72)
print(f"GOVERNANCE SCORECARD ({mode}) | Avg Latency: {avg_latency}s | Cost: $0.00")
print(f"  Exact-match accuracy:      {exact_acc}%  (strict: same rows and columns)")
print(f"  Answer-contains accuracy:  {contains_acc}%  (expected values present; extra columns allowed)")
print("=" * 72)
