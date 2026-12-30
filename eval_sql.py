"""Golden-dataset evaluation.

python eval_sql.py                      baseline: one prompt, one SQL query (SQL questions only)
python eval_sql.py --agent              the agent (routing, metric definitions, checks, refusals)
python eval_sql.py --agent --backend openai    same, with gpt-4o-mini (needs OPENAI_API_KEY)
python eval_sql.py --agent --only EVAL-08,EVAL-21    run just those questions

SQL questions are scored on the full result set. Refusal and lookup questions (agent only) pass when the
agent picks the expected tool. The scorecard reports tokens and an estimated dollar cost.
"""
import argparse
import os
import time

import duckdb
import pandas as pd
from pydantic import BaseModel

from agent import MeteredClient, estimate_cost, make_client, run_agent
from golden import GOLDEN_DATASET
from scoring import score_rows

parser = argparse.ArgumentParser()
parser.add_argument("--agent", action="store_true", help="evaluate the agent instead of the single-prompt baseline")
parser.add_argument("--only", default="", help="comma-separated question ids to run, e.g. EVAL-08,EVAL-21")
parser.add_argument("--backend", choices=["ollama", "openai"], default="ollama")
args = parser.parse_args()
USE_AGENT = args.agent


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

if args.backend == "openai" and not os.environ.get("OPENAI_API_KEY"):
    raise SystemExit("Set the OPENAI_API_KEY environment variable first (cmd: set OPENAI_API_KEY=sk-...).")
raw_client, model = make_client(args.backend, os.environ.get("OPENAI_API_KEY", ""))
client = MeteredClient(raw_client)  # adds up tokens across the whole run
con = duckdb.connect("business_data.duckdb", read_only=True)

results = []
mode = "agent" if USE_AGENT else "baseline"
print(f"Running golden dataset against {model} ({mode})...\n")

ONLY = {x.strip().upper() for x in args.only.split(",") if x.strip()}

for test in GOLDEN_DATASET:
    if ONLY and test["id"] not in ONLY:
        continue
    kind = test.get("type", "sql")
    if kind != "sql" and not USE_AGENT:
        continue  # the baseline has no router, screen or lookup tool, so these are agent-only
    start_time = time.time()

    if kind != "sql":
        r = run_agent(test["question"], client, model)
        latency = round(time.time() - start_time, 2)
        ok = r.tool == test["expect_tool"]
        status = "PASS" if ok else f"FAIL (expected tool {test['expect_tool']}, got {r.tool})"
        results.append({"id": test["id"], "kind": kind, "exact": ok, "contains": ok, "latency_sec": latency})
        print(f"[{test['id']}] {status} | Latency: {latency}s")
        print(f"   Q: {test['question']}")
        print(f"   Tool: {r.tool} | {r.message[:100]}\n")
        continue

    if USE_AGENT:
        agent_result = run_agent(test["question"], client, model)
        generated_sql = agent_result.sql or ""
        latency = round(time.time() - start_time, 2)
    else:
        response = client.beta.chat.completions.parse(
            model=model,
            messages=[
                {"role": "system", "content": f"Convert the question into a single DuckDB SELECT query using ONLY this schema:\n{SCHEMA_CONTEXT}"},
                {"role": "user", "content": test["question"]},
            ],
            response_format=SQLResponse,
            temperature=0,
        )
        latency = round(time.time() - start_time, 2)
        generated_sql = response.choices[0].message.parsed.sql_query.strip()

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

    results.append({"id": test["id"], "kind": "sql", "exact": level == "exact",
                    "contains": level in ("exact", "contains"), "latency_sec": latency})
    print(f"[{test['id']}] {status} | Latency: {latency}s")
    print(f"   Q: {test['question']}")
    print(f"   Generated SQL: {generated_sql}\n")

con.close()

df = pd.DataFrame(results)
sql_df = df[df["kind"] == "sql"]
other_df = df[df["kind"] != "sql"]
cost = estimate_cost(model, client.prompt_tokens, client.completion_tokens)
cost_label = f"${cost:.4f}" if cost else "$0.00"

print("=" * 72)
print(f"GOVERNANCE SCORECARD ({mode}, {model}) | Avg Latency: {round(df['latency_sec'].mean(), 2)}s | Cost: {cost_label}")
print(f"  SQL questions ({len(sql_df)}):")
print(f"    Exact-match accuracy:      {round(sql_df['exact'].mean() * 100, 1)}%  (strict: same rows and columns)")
print(f"    Answer-contains accuracy:  {round(sql_df['contains'].mean() * 100, 1)}%  (expected values present; extra columns allowed)")
if len(other_df):
    print(f"  Refusal and lookup questions ({len(other_df)}): {round(other_df['exact'].mean() * 100, 1)}% routed correctly")
print(f"  Tokens: {client.prompt_tokens} in, {client.completion_tokens} out, {client.calls} model calls")
print("=" * 72)
