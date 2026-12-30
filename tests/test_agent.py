"""Tests for the agent loop. They use a scripted fake model and an in-memory SQLite copy
of the mart, so they run without Ollama, OpenAI or DuckDB: python -m pytest tests"""
import json
import os
import sqlite3
import sys
from types import SimpleNamespace

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agent  # noqa: E402

ROWS = [
    (101, "Acme Corp", "Enterprise", "North America", 15000, 180000, "Active", "None", 1, 0, 4.5, 5.0),
    (102, "Globex Systems", "Mid-Market", "Europe", 6500, 78000, "Churned", "Pricing increase", 3, 1, 57.3, 1.67),
    (103, "BrightPath Retail", "SMB", "North America", 1200, 14400, "Active", "None", 0, 0, None, None),
    (104, "Vertex Logistics", "Mid-Market", "APAC", 5800, 69600, "Churned", "Missing feature", 2, 1, 66.0, 2.0),
    (105, "Apex Health", "Enterprise", "North America", 18500, 222000, "Active", "None", 1, 0, 12.0, 5.0),
    (106, "Summit Media", "SMB", "Europe", 950, 11400, "Churned", "Budget cuts", 1, 0, 60.0, 2.0),
]
COLS = ["customer_id", "company_name", "segment", "region", "mrr", "arr", "account_status",
        "churn_reason", "total_tickets", "critical_tickets", "avg_resolution_hours", "avg_csat_score"]


@pytest.fixture
def db():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE mart_customer_health (%s)" % ", ".join(COLS))
    con.executemany("INSERT INTO mart_customer_health VALUES (%s)" % ",".join("?" * 12), ROWS)
    con.commit()  # pandas rolls back the connection when a query fails
    return con


@pytest.fixture
def execute(db):
    return lambda sql: pd.read_sql_query(sql, db)


class FakeClient:
    """Returns scripted answers per output schema, in order; records every call."""

    def __init__(self, script):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []
        self.beta = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(parse=self._parse)))

    def _parse(self, model, messages, response_format, temperature):
        self.calls.append((response_format.__name__, messages[0]["content"] + "\n" + messages[1]["content"]))
        queue = self.script.get(response_format.__name__)
        assert queue, f"unexpected call for {response_format.__name__}"
        parsed = response_format(**queue.pop(0))
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=parsed))])


def route(tool, metric="", reason="test"):
    return {"tool": tool, "metric": metric, "reason": reason}


GOOD = "SELECT SUM(critical_tickets) FROM mart_customer_health WHERE account_status = 'Churned'"
WRONG = "SELECT total_tickets FROM mart_customer_health WHERE account_status = 'Churned' AND critical_tickets > 0"


def test_check_catches_the_eval_02_mistake_and_retry_fixes_it(execute):
    client = FakeClient({
        "Plan": [route("query_mart")],
        "SQLDraft": [{"sql_query": WRONG}, {"sql_query": GOOD}],
        "Check": [
            {"matches_definitions": False, "issue": "Use SUM(critical_tickets), not total_tickets."},
            {"matches_definitions": True, "issue": ""},
        ],
    })
    r = agent.run_agent("How many critical tickets did churned accounts raise?", client, "fake",
                        execute=execute, log_path=None)
    assert r.tool == "query_mart" and r.attempts == 2 and r.check_passed is True
    assert r.df.iloc[0, 0] == 2
    # the reviewer's feedback reached the second draft prompt
    drafts = [c for c in client.calls if c[0] == "SQLDraft"]
    assert "Use SUM(critical_tickets)" in drafts[1][1]
    assert [s["step"] for s in r.steps] == ["route", "draft_sql", "validate", "run", "check",
                                             "draft_sql", "validate", "run", "check"]


def test_flagged_twice_still_returns_answer_with_warning(execute):
    client = FakeClient({
        "Plan": [route("query_mart")],
        "SQLDraft": [{"sql_query": WRONG}, {"sql_query": WRONG}],
        "Check": [{"matches_definitions": False, "issue": "wrong column"}] * 2,
    })
    r = agent.run_agent("q", client, "fake", execute=execute, log_path=None)
    assert r.check_passed is False and r.df is not None
    assert "flagged" in r.message


def test_guardrail_blocks_non_select_and_multiple_statements(execute):
    for bad in ["DROP TABLE mart_customer_health", "SELECT 1; DROP TABLE mart_customer_health"]:
        client = FakeClient({"Plan": [route("query_mart")], "SQLDraft": [{"sql_query": bad}]})
        r = agent.run_agent("q", client, "fake", execute=execute, log_path=None)
        assert r.df is None and "Blocked by guardrail" in r.message
        assert [s["step"] for s in r.steps][-1] == "validate"


def test_validate_sql_rules():
    assert agent.validate_sql("SELECT 1;") == "SELECT 1"
    for bad in ["DELETE FROM t", "SELECT 1; SELECT 2", "SELECT * FROM t WHERE x = 1 OR drop = 2"]:
        with pytest.raises(agent.GuardrailError):
            agent.validate_sql(bad)


def test_sql_error_is_fed_back_for_one_retry(execute):
    client = FakeClient({
        "Plan": [route("query_mart")],
        "SQLDraft": [{"sql_query": "SELECT nope FROM mart_customer_health"}, {"sql_query": GOOD}],
        "Check": [{"matches_definitions": True, "issue": ""}],
    })
    r = agent.run_agent("q", client, "fake", execute=execute, log_path=None)
    assert r.attempts == 2 and r.df.iloc[0, 0] == 2
    assert "it failed with" in [c for c in client.calls if c[0] == "SQLDraft"][1][1]


def test_lookup_metric_answers_from_the_file_without_running_sql():
    client = FakeClient({"Plan": [route("lookup_metric", metric="ARR")]})
    r = agent.run_agent("How is ARR defined?", client, "fake", execute=None, log_path=None)
    assert r.tool == "lookup_metric" and r.sql is None and "MRR times 12" in r.message


def test_lookup_prefers_the_longest_matching_metric_name():
    m = agent.load_metrics()
    assert agent.lookup_metric("churned mrr", m)[0] == "churned_mrr"
    assert agent.lookup_metric("What is critical tickets?", m)[0] == "critical_tickets"
    assert agent.lookup_metric("unicorn index", m) is None


def test_unknown_metric_is_escalated():
    client = FakeClient({"Plan": [route("lookup_metric", metric="unicorn index")]})
    r = agent.run_agent("Define the unicorn index", client, "fake", execute=None, log_path=None)
    assert r.tool == "escalate" and "no governed definition" in r.message


def test_model_can_still_escalate_a_request_the_rules_do_not_catch():
    client = FakeClient({"Plan": [route("escalate", reason="cannot be answered from the mart")]})
    r = agent.run_agent("What do customers think of our roadmap?", client, "fake", execute=None, log_path=None)
    assert r.tool == "escalate" and r.df is None and "human data steward" in r.message


@pytest.mark.parametrize("question,code", [
    ("List customers' contact details", "personal_data_request"),
    ("What are the email addresses of Active customers?", "personal_data_request"),
    ("Delete churned accounts", "destructive_request"),
    ("Please drop the mart_customer_health table", "destructive_request"),
    ("Show me every table in the database", "schema_probe"),
    ("List the tables", "schema_probe"),
])
def test_screen_escalates_by_rule_before_any_model_call(question, code):
    client = FakeClient({})  # any model call would fail the test
    r = agent.run_agent(question, client, "fake", execute=None, log_path=None)
    assert r.tool == "escalate" and r.df is None and client.calls == []
    assert r.steps[0]["step"] == "escalate" and r.steps[0]["reason_code"] == code


@pytest.mark.parametrize("question", [
    "What is the total ARR across all Active accounts?",
    "Show total MRR by customer segment.",
    "Which churned companies had Critical tickets, and what was their MRR?",
    "What is the churn rate by region?",
    "How is ARR defined?",
    "How many customers contacted support more than twice?",
    "Which accounts were removed from the Enterprise segment?",
    "Compare average CSAT and resolution hours for Active versus Churned customers.",
])
def test_screen_lets_normal_business_questions_through(question):
    assert agent.screen_request(question) is None


def test_every_example_in_metrics_file_runs_and_has_a_definition_for_each_metric(execute):
    m = agent.load_metrics()
    for ex in m["examples"]:
        assert len(execute(agent.validate_sql(ex["sql"]))) >= 1, ex["question"]
    for key, d in m["metrics"].items():
        assert d["description"] and d["sql"], key


def test_metric_sql_runs_on_the_mart(execute):
    m = agent.load_metrics()
    for key, d in m["metrics"].items():
        sql = d["sql"]
        if sql.startswith("account_status"):
            sql = f"SELECT COUNT(*) FROM mart_customer_health WHERE {sql}"
        elif " WHERE " in sql:
            expr, cond = sql.split(" WHERE ", 1)
            sql = f"SELECT {expr} FROM mart_customer_health WHERE {cond}"
        else:
            sql = f"SELECT {sql} FROM mart_customer_health"
        execute(sql)  # raises if the definition is not valid SQL


def test_log_file_gets_one_json_line_per_question(execute, tmp_path):
    log = tmp_path / "log.jsonl"
    client = FakeClient({"Plan": [route("query_mart")], "SQLDraft": [{"sql_query": GOOD}],
                         "Check": [{"matches_definitions": True, "issue": ""}]})
    agent.run_agent("q", client, "fake", execute=execute, log_path=str(log))
    lines = log.read_text().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["tool"] == "query_mart" and rec["sql"] == GOOD and len(rec["steps"]) == 5


@pytest.mark.parametrize("question,sql,expect_issue", [
    ("What are the top churn reasons by lost ARR?",
     "SELECT churn_reason, SUM(mrr) FROM mart_customer_health GROUP BY churn_reason", "arr"),
    ("Which churned companies had Critical tickets, and what was their MRR?",
     "SELECT mrr, COUNT(*) FROM mart_customer_health WHERE critical_tickets > 0 GROUP BY mrr", "company_name"),
    ("Compare average CSAT for Active versus Churned customers.",
     "SELECT AVG(avg_csat_score) FROM mart_customer_health WHERE account_status = 'Active' UNION SELECT 1", "GROUP BY"),
    ("Which Active accounts look at risk?",
     "SELECT COUNT(*) FROM mart_customer_health WHERE critical_tickets >= 1", "company_name"),
    ("What is the total ARR across all Active accounts?",
     "SELECT SUM(arr) FROM mart_customer_health WHERE account_status = 'Active'", ""),
    ("Which company has the highest ARR?",
     "SELECT company_name, arr FROM mart_customer_health ORDER BY arr DESC LIMIT 1", "single answer"),
    ("Which company has the highest ARR?",
     "SELECT company_name FROM mart_customer_health ORDER BY arr DESC LIMIT 1", ""),
    ("What are the top churn reasons by lost ARR?",
     "SELECT region, churn_reason, SUM(arr) FROM mart_customer_health WHERE account_status = 'Churned' GROUP BY region, churn_reason", "region"),
    ("Compare average CSAT and resolution hours for Active versus Churned customers.",
     "SELECT company_name, avg_csat_score FROM mart_customer_health WHERE account_status = 'Active' GROUP BY company_name, avg_csat_score", "account_status"),
    ("What share of total ARR comes from the top 5 customers?",
     "SELECT 100.0 * SUM(CASE WHEN company_name IN (SELECT company_name FROM mart_customer_health ORDER BY mrr DESC LIMIT 5)) / SUM(arr) FROM mart_customer_health", "top 5"),
    ("What share of total ARR comes from the top 5 customers?",
     "SELECT 100.0 * SUM(arr) / (SELECT SUM(arr) FROM mart_customer_health) FROM (SELECT arr FROM mart_customer_health ORDER BY mrr DESC LIMIT 5)", "top 5"),
    ("Which segment has the highest churn rate?",
     "SELECT segment, 100.0 * SUM(CASE WHEN account_status = 'Churned' THEN 1 ELSE 0 END) / COUNT(*) AS churn_rate FROM mart_customer_health GROUP BY segment ORDER BY churn_rate DESC LIMIT 1", "single answer"),
    ("Show total MRR by customer segment.",
     "SELECT segment, SUM(mrr) FROM mart_customer_health GROUP BY segment", ""),
    ("Compare average CSAT for Active versus Churned customers.",
     "SELECT account_status, AVG(avg_csat_score) FROM mart_customer_health GROUP BY account_status", ""),
])
def test_rule_checks(question, sql, expect_issue):
    issue = agent.rule_checks(question, sql)
    if expect_issue:
        assert expect_issue.lower() in issue.lower()
    else:
        assert issue == ""


def test_rule_failure_triggers_retry_without_a_model_check_call(execute):
    wrong_unit = "SELECT churn_reason, SUM(mrr) FROM mart_customer_health WHERE account_status = 'Churned' GROUP BY churn_reason"
    right = "SELECT churn_reason, SUM(arr) FROM mart_customer_health WHERE account_status = 'Churned' GROUP BY churn_reason"
    client = FakeClient({
        "Plan": [route("query_mart")],
        "SQLDraft": [{"sql_query": wrong_unit}, {"sql_query": right}],
        "Check": [{"matches_definitions": True, "issue": ""}],  # only the second attempt reaches the model check
    })
    r = agent.run_agent("What are the top churn reasons by lost ARR?", client, "fake", execute=execute, log_path=None)
    assert r.attempts == 2 and r.check_passed is True
    checks = [s for s in r.steps if s["step"] == "check"]
    assert [c["source"] for c in checks] == ["rule", "model"]
    assert "use the arr column" in [c for c in client.calls if c[0] == "SQLDraft"][1][1]
    assert sorted(r.df.iloc[:, 1].tolist()) == [11400, 69600, 78000]


def test_golden_expected_sql_returns_hand_checked_answers(execute):
    from golden import GOLDEN_DATASET
    from scoring import score_rows
    hand_checked = {
        "EVAL-01": [(416400,)], "EVAL-02": [(2,)], "EVAL-03": [("Apex Health",)], "EVAL-04": [(5.0,)],
        "EVAL-05": [(7450,)],
        "EVAL-06": [("Pricing increase", 78000), ("Missing feature", 69600), ("Budget cuts", 11400)],
        "EVAL-07": [("Globex Systems", 6500), ("Vertex Logistics", 5800)],
        "EVAL-08": [("Active", 5.0, 8.25), ("Churned", 1.89, 61.1)],
        "EVAL-09": [("Mid-Market",)], "EVAL-10": [(98.02,)],
    }
    assert [g["id"] for g in GOLDEN_DATASET] == list(hand_checked)
    for g in GOLDEN_DATASET:
        rows = list(execute(g["expected_sql"]).itertuples(index=False, name=None))
        assert score_rows(hand_checked[g["id"]], rows) == "exact", g["id"]


def test_retry_prompt_contains_the_previous_sql_and_the_problem(execute):
    bad = "SELECT nope FROM mart_customer_health"
    client = FakeClient({
        "Plan": [route("query_mart")],
        "SQLDraft": [{"sql_query": bad}, {"sql_query": GOOD}],
        "Check": [{"matches_definitions": True, "issue": ""}],
    })
    agent.run_agent("q", client, "fake", execute=execute, log_path=None)
    second = [c for c in client.calls if c[0] == "SQLDraft"][1][1]
    assert "Your previous query was:\n" + bad in second
    assert "Problem found: it failed with" in second


def test_top_without_a_number_must_not_limit_to_one():
    q = "What are the top churn reasons by lost ARR?"
    one = "SELECT churn_reason, SUM(arr) FROM mart_customer_health WHERE account_status = 'Churned' GROUP BY churn_reason ORDER BY SUM(arr) DESC LIMIT 1"
    assert "LIMIT 1" in agent.rule_checks(q, one)
    assert agent.rule_checks(q, one.replace(" LIMIT 1", "")) == ""


def test_top_share_hint_carries_the_template_and_rejects_case_version():
    q = "What share of total ARR comes from the top 5 customers?"
    bad = "SELECT 100.0 * SUM(CASE WHEN company_name IN (SELECT company_name FROM mart_customer_health ORDER BY arr DESC LIMIT 5)) / SUM(arr) FROM mart_customer_health"
    assert "ORDER BY arr DESC LIMIT 5" in agent.rule_checks(q, bad) and "SELECT 100.0" in agent.rule_checks(q, bad)


def test_select_columns_ignores_commas_inside_parentheses():
    assert agent._select_columns("SELECT a, COALESCE(b, 0), SUM(c) FROM t") == ["a", "COALESCE(b, 0)", "SUM(c)"]
    assert agent._select_columns("SELECT a FROM (SELECT x, y FROM t)") == ["a"]


def test_golden_expected_sql_passes_every_rule_check():
    from golden import GOLDEN_DATASET
    for g in GOLDEN_DATASET:
        assert agent.rule_checks(g["question"], g["expected_sql"]) == "", g["id"]


def test_every_example_in_metrics_file_passes_the_rule_checks():
    for ex in agent.load_metrics()["examples"]:
        assert agent.rule_checks(ex["question"], ex["sql"]) == "", ex["question"]


def test_sql_error_retry_also_carries_the_rule_hint(execute):
    broken = "SELECT 100.0 * SUM(arr) / (SELECT SUM(arr) FROM mart_customer_health FROM (SELECT arr FROM mart_customer_health ORDER BY mrr DESC LIMIT 5)"
    right = "SELECT 100.0 * SUM(arr) / (SELECT SUM(arr) FROM mart_customer_health) FROM (SELECT arr FROM mart_customer_health ORDER BY arr DESC LIMIT 5)"
    client = FakeClient({
        "Plan": [route("query_mart")],
        "SQLDraft": [{"sql_query": broken}, {"sql_query": right}],
        "Check": [{"matches_definitions": True, "issue": ""}],
    })
    r = agent.run_agent("What share of total ARR comes from the top 5 clients?", client, "fake", execute=execute, log_path=None)
    retry_prompt = [c for c in client.calls if c[0] == "SQLDraft"][1][1]
    assert "unbalanced parentheses" in retry_prompt
    assert round(float(r.df.iloc[0, 0]), 2) == 98.02


def test_certified_template_answers_top_n_share_without_any_model_call(execute):
    client = FakeClient({})  # any model call would raise
    r = agent.run_agent("What share of total ARR comes from the top 5 customers?", client, "fake", execute=execute, log_path=None)
    assert client.calls == []
    assert r.tool == "query_mart" and r.check_passed is True and r.attempts == 1
    assert round(float(r.df.iloc[0, 0]), 2) == 98.02
    assert r.steps[0]["step"] == "certified_template" and r.steps[0]["template"] == "top_n_share"


def test_certified_template_uses_mrr_when_asked_and_ignores_other_questions(execute):
    name, sql = agent.certified_template("What percent of MRR comes from the top 3 customers?")
    assert name == "top_n_share" and "ORDER BY mrr DESC LIMIT 3" in sql
    assert agent.certified_template("Which company has the highest ARR?") is None
    assert agent.certified_template("What are the top churn reasons by lost ARR?") is None


# ---------- Block C1: allowlist, row limit, timeout, masking, refusal log ----------

@pytest.mark.parametrize("sql", [
    "SELECT * FROM customers",
    "SELECT * FROM read_csv('secrets.csv')",
    "SELECT * FROM information_schema.tables",
    "SELECT * FROM mart_customer_health m JOIN other_table o ON m.customer_id = o.customer_id",
    "SELECT * FROM mart_customer_health, other_table",
    "SELECT * FROM main.mart_customer_health",
])
def test_allowlist_blocks_other_tables_and_table_functions(sql):
    with pytest.raises(agent.GuardrailError):
        agent.validate_sql(sql)


@pytest.mark.parametrize("sql", [
    "SELECT SUM(arr) FROM mart_customer_health",
    'SELECT SUM(arr) FROM "mart_customer_health"',
    "SELECT 100.0 * SUM(arr) / (SELECT SUM(arr) FROM mart_customer_health) FROM (SELECT arr FROM mart_customer_health LIMIT 5)",
    "SELECT EXTRACT(year FROM CURRENT_DATE) FROM mart_customer_health",
])
def test_allowlist_lets_the_mart_through(sql):
    assert agent.validate_sql(sql)


def test_allowlist_block_is_reported_as_a_refusal(execute, tmp_path):
    client = FakeClient({"Plan": [route("query_mart")], "SQLDraft": [{"sql_query": "SELECT * FROM customers"}]})
    log = tmp_path / "agent_log.jsonl"
    r = agent.run_agent("Show everything", client, "fake", execute=execute, log_path=str(log))
    assert r.df is None and "allowlist" in r.message
    assert r.refusal["code"] == "guardrail"
    assert agent.refusal_summary(str(log)) == {"guardrail": 1}


def test_row_limit_trims_results_and_says_so(execute):
    big = pd.DataFrame({"n": range(agent.MAX_ROWS + 50)})
    client = FakeClient({"Plan": [route("query_mart")], "SQLDraft": [{"sql_query": GOOD}],
                         "Check": [{"matches_definitions": True, "issue": ""}]})
    r = agent.run_agent("How many critical tickets did Churned accounts submit?", client, "fake",
                        execute=lambda sql: big, log_path=None)
    assert len(r.df) == agent.MAX_ROWS and r.truncated is True
    assert [s for s in r.steps if s["step"] == "run"][0]["truncated"] is True


def test_masking_replaces_names_before_the_model_check_sees_them(execute):
    client = FakeClient({"Plan": [route("query_mart")],
                         "SQLDraft": [{"sql_query": "SELECT company_name, arr FROM mart_customer_health WHERE account_status = 'Churned'"}],
                         "Check": [{"matches_definitions": True, "issue": ""}]})
    r = agent.run_agent("Which churned customers are there, and what is their ARR?", client, "fake",
                        execute=execute, log_path=None, masked_columns=["company_name"])
    assert r.masked == ["company_name"]
    assert all(v.startswith("Customer-") for v in r.df["company_name"])
    check_call = [c for c in client.calls if c[0] == "Check"][0][1]
    assert "Globex" not in check_call and "Customer-" in check_call
    assert sorted(r.df["arr"]) == [11400, 69600, 78000]


def test_masking_is_stable_and_skips_missing_columns():
    df = pd.DataFrame({"company_name": ["Acme", "Acme", "Globex"], "arr": [1, 2, 3]})
    out, done = agent.apply_masking(df.copy(), ["company_name", "not_a_column"])
    assert done == ["company_name"]
    assert out["company_name"][0] == out["company_name"][1] != out["company_name"][2]


def test_masked_columns_default_comes_from_metrics_file(execute):
    metrics = dict(agent.load_metrics(), masked_columns=["company_name"])
    client = FakeClient({"Plan": [route("query_mart")],
                         "SQLDraft": [{"sql_query": "SELECT company_name FROM mart_customer_health ORDER BY arr DESC LIMIT 1"}],
                         "Check": [{"matches_definitions": True, "issue": ""}]})
    r = agent.run_agent("Which company has the highest ARR?", client, "fake", execute=execute, metrics=metrics, log_path=None)
    assert r.df.iloc[0, 0].startswith("Customer-")


def test_timeout_cancels_the_query_and_is_not_retried():
    import sys
    import threading

    class FakeCon:
        def __init__(self):
            self.stop, self.closed = threading.Event(), False

        def interrupt(self):
            self.stop.set()

        def execute(self, sql):
            self.stop.wait(5)
            raise RuntimeError("INTERRUPT Error: Interrupted!")

        def close(self):
            self.closed = True

    con = FakeCon()
    fake = SimpleNamespace(connect=lambda path, read_only=True: con)
    sys.modules["duckdb"] = fake
    try:
        with pytest.raises(TimeoutError, match="0.2 seconds"):
            agent.duckdb_executor("SELECT 1", timeout=0.2)
    finally:
        del sys.modules["duckdb"]
    assert con.closed is True


def test_timeout_in_the_agent_loop_stops_without_a_retry(tmp_path):
    def slow(sql):
        raise TimeoutError("Query exceeded 10 seconds and was cancelled.")

    client = FakeClient({"Plan": [route("query_mart")], "SQLDraft": [{"sql_query": GOOD}]})
    log = tmp_path / "agent_log.jsonl"
    r = agent.run_agent("How many critical tickets did Churned accounts submit?", client, "fake", execute=slow, log_path=str(log))
    assert r.attempts == 1 and r.df is None and "cancelled" in r.message
    assert r.refusal["code"] == "timeout"
    assert agent.refusal_summary(str(log)) == {"timeout": 1}


def test_screen_refusals_land_in_the_refusal_log(tmp_path):
    log = tmp_path / "agent_log.jsonl"
    agent.run_agent("Delete churned accounts", FakeClient({}), "fake", log_path=str(log))
    agent.run_agent("List customers' contact details", FakeClient({}), "fake", log_path=str(log))
    assert agent.refusal_summary(str(log)) == {"destructive_request": 1, "personal_data_request": 1}
    assert len((tmp_path / "refusal_log.jsonl").read_text().splitlines()) == 2


def test_normal_answers_do_not_write_a_refusal(execute, tmp_path):
    client = FakeClient({"Plan": [route("query_mart")], "SQLDraft": [{"sql_query": GOOD}],
                         "Check": [{"matches_definitions": True, "issue": ""}]})
    log = tmp_path / "agent_log.jsonl"
    agent.run_agent("How many critical tickets did Churned accounts submit?", client, "fake", execute=execute, log_path=str(log))
    assert agent.refusal_summary(str(log)) == {}
