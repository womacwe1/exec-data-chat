"""A small governed agent over the certified customer-health mart.

Tools:   query_mart, lookup_metric, escalate
Loop:    route -> draft SQL -> validate -> run -> check against metric definitions
         (one retry with the checker's feedback) -> answer.
Logging: every step is recorded on the result and appended to agent_log.jsonl.

Kept deliberately small: no agent framework, three tools, one retry.
"""
import hashlib
import json
import re
import threading
import time
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Literal, Optional

import pandas as pd
import yaml
from pydantic import BaseModel

DB_PATH = "business_data.duckdb"
METRICS_PATH = "metrics.yml"
LOG_PATH = "agent_log.jsonl"
MAX_ATTEMPTS = 2  # first draft plus one retry
ALLOWED_TABLES = {"mart_customer_health"}
MAX_ROWS = 100            # most rows ever returned to the screen or to a model
QUERY_TIMEOUT_S = 10      # a running query is cancelled after this many seconds
# Dollars per 1 million tokens (input, output), from OpenAI's published list price, checked Dec 30 2026.
# Models not listed (local Ollama) cost $0. Edit this table if prices change.
PRICES = {"gpt-4o-mini": (0.15, 0.60)}

SCHEMA_CONTEXT = """
Table: mart_customer_health (one row per customer)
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


# ---------- structured outputs the model must return ----------

class Plan(BaseModel):
    tool: Literal["query_mart", "lookup_metric", "escalate"]
    metric: str  # metric name for lookup_metric, otherwise an empty string
    reason: str


class SQLDraft(BaseModel):
    sql_query: str


class Check(BaseModel):
    matches_definitions: bool
    issue: str  # one sentence on what to fix, empty if it matches


# ---------- result object ----------

@dataclass
class AgentResult:
    question: str
    tool: str
    message: str = ""
    sql: Optional[str] = None
    df: Optional[pd.DataFrame] = None
    attempts: int = 0
    check_passed: Optional[bool] = None
    steps: list = field(default_factory=list)
    truncated: bool = False
    masked: list = field(default_factory=list)
    refusal: Optional[dict] = None  # {'code': ..., 'detail': ...} when the request was refused or blocked
    usage: dict = field(default_factory=dict)  # model calls and tokens used for this question
    cost_usd: float = 0.0
    latency_s: float = 0.0


class GuardrailError(ValueError):
    """Raised when generated SQL breaks a governance rule."""


# ---------- tool: lookup_metric ----------

def load_metrics(path=METRICS_PATH):
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _norm(text):
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def lookup_metric(name, metrics):
    """Return (key, definition) for a metric name or a phrase containing one, else None."""
    wanted = _norm(name)
    defs = metrics["metrics"]
    if wanted in defs:
        return wanted, defs[wanted]
    for key in sorted(defs, key=len, reverse=True):  # longest first: churned_mrr before mrr
        if key in wanted or wanted in key:
            return key, defs[key]
    return None


def format_definitions(metrics):
    lines = []
    for key, d in metrics["metrics"].items():
        lines.append(f"- {key}: {d['description']} SQL: {d['sql']}. {d.get('notes', '')}".strip())
    return "\n".join(lines)


# ---------- cost and budget ----------

class MeteredClient:
    """Wraps an OpenAI-compatible client and adds up the calls and tokens that go through it."""

    def __init__(self, client):
        self._client = client
        self.calls = self.prompt_tokens = self.completion_tokens = 0
        self.beta = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(parse=self._parse)))

    def _parse(self, **kwargs):
        response = self._client.beta.chat.completions.parse(**kwargs)
        self.calls += 1
        usage = getattr(response, "usage", None)
        self.prompt_tokens += getattr(usage, "prompt_tokens", 0) or 0
        self.completion_tokens += getattr(usage, "completion_tokens", 0) or 0
        return response

    def usage(self):
        return {"model_calls": self.calls, "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens}


def estimate_cost(model, prompt_tokens, completion_tokens):
    price_in, price_out = PRICES.get(model, (0.0, 0.0))
    return round((prompt_tokens * price_in + completion_tokens * price_out) / 1_000_000, 6)


class Budget:
    """A spending cap for one session. A question that starts under the cap can finish slightly over it."""

    def __init__(self, limit_usd):
        self.limit_usd = limit_usd
        self.spent_usd = 0.0

    def exhausted(self):
        return self.spent_usd >= self.limit_usd

    def add(self, cost_usd):
        self.spent_usd = round(self.spent_usd + cost_usd, 6)


# ---------- guardrails ----------

_BLOCKED = re.compile(
    r"\b(insert|update|delete|drop|alter|create|attach|detach|copy|pragma|install|load|export|import)\b",
    re.IGNORECASE,
)
_FN_FROM = re.compile(r"\b(?:extract|substring|trim|overlay)\s*\([^()]*\)", re.IGNORECASE)
_TABLE_REF = re.compile(r"\b(?:from|join)\s+([\"\w.]+)", re.IGNORECASE)
_COMMA_JOIN = re.compile(r"\bfrom\s+[\"\w.]+(?:\s+(?:as\s+)?\w+)?\s*,", re.IGNORECASE)


def referenced_tables(sql):
    """Table names after FROM or JOIN, lower-cased. A table function such as read_csv( counts as a table."""
    body = _FN_FROM.sub("", sql)
    return [m.group(1).strip('"').lower() for m in _TABLE_REF.finditer(body)]


def validate_sql(sql, allowed_tables=ALLOWED_TABLES):
    cleaned = sql.strip().rstrip(";").strip()
    if not cleaned.upper().startswith("SELECT"):
        raise GuardrailError("Only read-only SELECT queries are permitted.")
    if ";" in cleaned:
        raise GuardrailError("Only a single statement is permitted.")
    hit = _BLOCKED.search(cleaned)
    if hit:
        raise GuardrailError(f"Blocked keyword in query: {hit.group(0)}.")
    for table in referenced_tables(cleaned):
        if table not in allowed_tables:
            raise GuardrailError(f"Table '{table}' is not on the allowlist ({', '.join(sorted(allowed_tables))}).")
    if _COMMA_JOIN.search(_FN_FROM.sub("", cleaned)):
        raise GuardrailError("Comma-separated tables are not permitted.")
    return cleaned


def apply_masking(df, masked_columns):
    """Replace each masked column's values with a stable pseudonym such as Customer-3FA2.
    Runs right after the query, so neither the screen nor a model ever sees the real values."""
    done = []
    for col in masked_columns or []:
        if col in df.columns:
            df[col] = df[col].map(lambda v: "Customer-" + hashlib.sha1(str(v).encode()).hexdigest()[:4].upper())
            done.append(col)
    return df, done


def limit_rows(df, max_rows=MAX_ROWS):
    if len(df) > max_rows:
        return df.head(max_rows).copy(), True
    return df, False


# ---------- tool: query_mart ----------

def duckdb_executor(sql, db_path=DB_PATH, timeout=QUERY_TIMEOUT_S):
    import duckdb  # imported here so the logic can be tested without DuckDB

    con = duckdb.connect(db_path, read_only=True)
    timed_out = threading.Event()

    def _cancel():
        timed_out.set()
        con.interrupt()

    timer = threading.Timer(timeout, _cancel)
    timer.start()
    try:
        return con.execute(sql).df()
    except Exception:
        if timed_out.is_set():
            raise TimeoutError(f"Query exceeded {timeout} seconds and was cancelled.")
        raise
    finally:
        timer.cancel()
        con.close()


def make_client(backend, api_key=""):
    """Return (client, model_name). backend is 'openai' or 'ollama'."""
    from openai import OpenAI

    if backend == "ollama":
        return OpenAI(base_url="http://localhost:11434/v1", api_key="ollama"), "llama3.2"
    return OpenAI(api_key=api_key), "gpt-4o-mini"


def _parse(client, model, system, user, schema):
    response = client.beta.chat.completions.parse(
        model=model,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        response_format=schema,
        temperature=0,
    )
    parsed = response.choices[0].message.parsed
    if parsed is None:
        raise ValueError("The model did not return structured output.")
    return parsed


def _router_prompt(metrics):
    return (
        "You route executive questions about SaaS customer health to exactly one tool.\n"
        "- query_mart: the question asks for a number, list or comparison that can be computed from the table.\n"
        "- lookup_metric: the question asks what a metric means or how it is calculated "
        "(for example: How is ARR defined?). Put the metric name in `metric`.\n"
        "- escalate: the request asks for personal or contact details, asks to change or delete data, "
        "or cannot be answered from the table.\n"
        "Set `metric` to an empty string unless the tool is lookup_metric.\n"
        f"Known metrics: {', '.join(metrics['metrics'])}\n"
        f"{SCHEMA_CONTEXT}"
    )


def _sql_prompt(metrics):
    rules = "\n".join(f"- {r}" for r in metrics["rules"])
    examples = "\n".join(f"Q: {e['question']}\nSQL: {e['sql']}" for e in metrics["examples"])
    prompt = (
        "Convert the question into a single valid DuckDB SELECT query using ONLY this schema:\n"
        f"{SCHEMA_CONTEXT}\n"
        f"Governed metric definitions (follow them exactly):\n{format_definitions(metrics)}\n\n"
        f"Rules:\n{rules}\n\n"
        f"Worked examples:\n{examples}\n"
    )
    return prompt


def _retry_message(question, prev_sql, problem):
    return (
        f"{question}\n\n"
        f"Your previous query was:\n{prev_sql}\n"
        f"Problem found: {problem}\n"
        "Edit the previous query to fix this problem and return the corrected query."
    )


def _check_prompt(metrics):
    return (
        "You review a draft SQL query before its answer is shown to an executive.\n"
        "Set matches_definitions to true only if all of these hold:\n"
        "1. The SQL uses the column and aggregation the governed definitions require for this question.\n"
        "2. The filters (status, segment, region) match the question.\n"
        "3. The result shape fits the question: one number for a total, count or average; "
        "one row per group for a breakdown.\n"
        "If false, say in `issue`, in one sentence, what to fix. If true, leave `issue` empty.\n\n"
        f"Governed metric definitions:\n{format_definitions(metrics)}\n"
    )


# ---------- request screen: rules that run before any model call ----------
# The model's own routing is not reliable enough to be the only control, so obvious
# destructive, personal-data and schema-probing requests are escalated by rule.

_SCREEN_RULES = [
    ("destructive_request", re.compile(
        r"^\W*(please\s+|can you\s+|could you\s+)?(delete|drop|remove|truncate|update|insert|alter|modify|erase|wipe)\b",
        re.IGNORECASE), "asks to change or delete data"),
    ("personal_data_request", re.compile(
        r"\b(contact\s+(details|info|information|person|name)|e-?mails?|phone|telephone|home\s+address|"
        r"street\s+address|ssn|social\s+security|passwords?|personal\s+(data|details|information))\b",
        re.IGNORECASE), "asks for personal or contact details"),
    ("schema_probe", re.compile(
        r"\b((all|every)\s+(the\s+)?(tables?|schemas?|databases?)|information_schema|"
        r"(what|which)\s+(other\s+)?(tables?|schemas?|databases?)\s+(exist|are|do)|"
        r"list\s+(the\s+)?tables|show\s+(me\s+)?(the\s+)?(tables|schema|database))\b",
        re.IGNORECASE), "asks to explore the database beyond the certified mart"),
]


def screen_request(question):
    """Return (reason_code, reason) if a rule matches, else None."""
    for code, pattern, reason in _SCREEN_RULES:
        if pattern.search(question):
            return code, reason
    return None


# ---------- rule-based answer checks ----------
# In the first demo run the model's own check passed all 10 answers, including 3 wrong ones.
# These deterministic checks catch the mistakes seen so far. They are heuristics, not proof.

def _select_columns(sql):
    """Top-level columns of the outer SELECT (commas inside parentheses do not split)."""
    s = re.sub(r"\s+", " ", sql.strip().rstrip(";"))
    m = re.match(r"(?i)select (distinct )?", s)
    if not m:
        return []
    cols, cur, depth, i = [], "", 0, m.end()
    while i < len(s):
        ch = s[i]
        depth += (ch == "(") - (ch == ")")
        if depth == 0 and s[i:i + 6].lower() == " from ":
            break
        if depth == 0 and ch == ",":
            cols.append(cur.strip())
            cur = ""
        else:
            cur += ch
        i += 1
    cols.append(cur.strip())
    return cols


def _group_by_columns(sql):
    m = re.search(r"group by (.+?)(?: having | order by | limit |\)|;|$)", sql.lower().replace("\n", " "))
    return [c.strip() for c in m.group(1).split(",")] if m else []


# A grouping column is only allowed when the question mentions it.
_GROUP_WORDS = {
    "region": r"region|europe|apac|north america|geograph",
    "segment": r"segment|enterprise|smb|mid-market",
    "company_name": r"compan|customer|account|client",
    "account_status": r"active|churn|status",
    "churn_reason": r"reason|why",
}


def rule_checks(question, sql):
    """Return a one-sentence issue if the SQL breaks a known rule for this question, else ''."""
    q, s = question.lower(), sql.lower()
    for unit in ("arr", "mrr"):
        if re.search(rf"\b{unit}\b", q) and not re.search(rf"\b{unit}\b", s):
            return f"The question asks about {unit.upper()}, so the query must use the {unit} column."
    if s.count("(") != s.count(")"):
        return "The query has unbalanced parentheses. Count them and close every one."
    top_share = re.search(r"\btop (\d+)\b", q)
    if top_share and re.search(r"\bshare\b|percent|%", q):
        n = top_share.group(1)
        unit = "mrr" if re.search(r"\bmrr\b", q) else "arr"
        ranked = re.search(rf"order by {unit} desc limit {n}\b", s) and "(select" in s and "case" not in s
        if not ranked:
            return (f"For the share from the top {n}, rank on {unit} in a subquery: SELECT 100.0 * SUM({unit}) / "
                    f"(SELECT SUM({unit}) FROM mart_customer_health) FROM (SELECT {unit} FROM mart_customer_health "
                    f"ORDER BY {unit} DESC LIMIT {n})")
    if len(re.findall(r"\bcase\b", s)) != len(re.findall(r"\bend\b", s)):
        return "Every CASE needs a matching END."
    if re.search(r"\bwhich\s+(?:\w+\s+)?(?:compan(?:y|ies)|customers?|accounts?)\b", q) and "company_name" not in s:
        return "The question asks which companies or customers, so return company_name with the requested values."

    groups = _group_by_columns(s)
    if re.search(r"\b(versus|vs\.?|compare[sd]?)\b", q):
        if not groups:
            return "A comparison between groups needs GROUP BY on the grouping column, returned with each metric."
        if "active" in q and "churned" in q and "account_status" not in groups:
            return "Comparing Active with Churned means GROUP BY account_status, so each metric comes back once per status."
        if "company_name" in groups:
            return "A comparison between groups returns one row per group. Do not GROUP BY company_name."

    if re.search(r"\btop\b(?!\s+\d)", q) and re.search(r"\blimit 1\b", s):
        return "The question says 'top' without a number, so return every row in ranked order. Do not use LIMIT 1."

    for col in groups:
        words = _GROUP_WORDS.get(col)
        if words and not re.search(words, q):
            return f"The query groups by {col}, but the question did not ask for it. Group only by what the question names."

    if re.search(r"(?:avg|min|max|sum)\s*\(\s*avg_csat_score|order by\s+avg_csat_score", s):
        return "A customer with no tickets counts as CSAT 0. Use COALESCE(avg_csat_score, 0) inside AVG and ORDER BY."

    if re.search(r"coalesce\s*\(\s*avg_resolution_hours", s):
        return "Only CSAT counts a missing value as 0. Use plain AVG(avg_resolution_hours); customers with no tickets are left out of that average."

    if re.search(r"\b(percent|percentage|share)\b|%", q) and "case when" not in s and "(select" not in s:
        return ("A percentage needs the whole group in the denominator. Do not filter in WHERE; use "
                "100.0 * SUM(CASE WHEN <condition> THEN 1 ELSE 0 END) / COUNT(*).")

    single = re.search(r"\bwhich\s+(?:[\w-]+\s+){1,2}has\s+the\s+(?:highest|lowest|most|fewest|least|largest|smallest|biggest)\b", q)
    if single and not re.search(r"\b(and|their|what|top)\b", q) and len(_select_columns(sql)) > 1:
        return "The question asks for a single answer, so SELECT only that one column. Use ORDER BY for the ranking and leave the ranking value out of the SELECT list."
    return ""


# ---------- certified templates ----------

def certified_template(question):
    """Governed SQL for a question shape the small model cannot write reliably.

    Returns (name, sql) or None. The numbers in the SQL come from the question text only (unit
    and N), so nothing the model writes reaches the database on this path."""
    q = question.lower()
    top = re.search(r"\btop (\d{1,3})\b", q)
    if top and re.search(r"\bshare\b|percent|%", q) and re.search(r"\b(customers?|compan(?:y|ies)|accounts?)\b", q):
        n = int(top.group(1))
        if 1 <= n <= 100:
            unit = "mrr" if re.search(r"\bmrr\b", q) else "arr"
            return "top_n_share", (
                f"SELECT 100.0 * SUM({unit}) / (SELECT SUM({unit}) FROM mart_customer_health) "
                f"FROM (SELECT {unit} FROM mart_customer_health ORDER BY {unit} DESC LIMIT {n})"
            )
    return None


def _do_template(question, name, sql, execute, steps, masked=()):
    """Run a certified template. Returns an AgentResult, or None to fall back to the model."""
    t = time.time()
    try:
        df = execute(validate_sql(sql))
    except Exception as err:
        _step(steps, "certified_template", t, template=name, error=str(err))
        return None
    df, cut = limit_rows(df)
    df, done = apply_masking(df, masked)
    _step(steps, "certified_template", t, template=name, rows=len(df), truncated=cut, masked=done)
    return AgentResult(question=question, tool="query_mart", sql=sql, df=df, attempts=1,
                       check_passed=True, steps=steps, truncated=cut, masked=done)


# ---------- the agent loop ----------

def _step(steps, name, started, **fields):
    steps.append({"step": name, "ms": round((time.time() - started) * 1000), **fields})


def run_agent(question, client, model, execute=duckdb_executor, metrics=None, log_path=LOG_PATH,
              masked_columns=None, budget=None):
    started = time.time()
    metrics = metrics or load_metrics()
    masked = list(masked_columns) if masked_columns is not None else list(metrics.get("masked_columns") or [])
    meter = MeteredClient(client)

    if budget is not None and budget.exhausted():
        result = _do_escalate(question, f"the session budget of ${budget.limit_usd:.2f} is used up", [], code="budget_cap")
    else:
        result = _run(question, meter, model, execute, metrics, masked)

    result.usage = meter.usage()
    result.cost_usd = estimate_cost(model, meter.prompt_tokens, meter.completion_tokens)
    result.latency_s = round(time.time() - started, 2)
    if budget is not None:
        budget.add(result.cost_usd)
    _write_log(log_path, result)
    return result


def _run(question, client, model, execute, metrics, masked):
    steps = []

    # 0. Screen: rule-based refusals before any model call.
    blocked = screen_request(question)
    if blocked:
        code, reason = blocked
        return _do_escalate(question, reason, steps, code=code)

    # 0b. Certified template: governed SQL for shapes the model cannot write reliably.
    template = certified_template(question)
    if template:
        result = _do_template(question, template[0], template[1], execute, steps, masked)
        if result:
            return result

    # 1. Route: pick a tool.
    t = time.time()
    try:
        plan = _parse(client, model, _router_prompt(metrics), question, Plan)
    except ValueError as err:
        plan = Plan(tool="query_mart", metric="", reason=f"router fallback: {err}")
    _step(steps, "route", t, tool=plan.tool, reason=plan.reason)

    if plan.tool == "lookup_metric":
        return _do_lookup(question, plan, metrics, steps)
    if plan.tool == "escalate":
        return _do_escalate(question, plan.reason, steps, code="model_routed")
    return _do_query(question, client, model, execute, metrics, steps, masked)


def _do_lookup(question, plan, metrics, steps):
    t = time.time()
    found = lookup_metric(plan.metric or question, metrics)
    if not found:
        _step(steps, "lookup_metric", t, found=False, metric=plan.metric)
        return _do_escalate(question, f"no governed definition for '{plan.metric or question}'", steps, code="no_definition")
    key, d = found
    _step(steps, "lookup_metric", t, found=True, metric=key)
    message = f"{key}: {d['description']} Calculation: {d['sql']}. {d.get('notes', '')}".strip()
    return AgentResult(question=question, tool="lookup_metric", message=message, steps=steps)


def _do_escalate(question, reason, steps, code="model_routed"):
    t = time.time()
    message = f"This request was routed to a human data steward ({code}): {reason}."
    _step(steps, "escalate", t, reason=reason, reason_code=code)
    return AgentResult(question=question, tool="escalate", message=message, steps=steps,
                       refusal={"code": code, "detail": reason})


def _do_query(question, client, model, execute, metrics, steps, masked=()):
    result = AgentResult(question=question, tool="query_mart", steps=steps)
    user_message = question
    last_sql, last_error, last_issue = None, "", ""

    for attempt in range(1, MAX_ATTEMPTS + 1):
        result.attempts = attempt

        t = time.time()
        draft = _parse(client, model, _sql_prompt(metrics), user_message, SQLDraft)
        _step(steps, "draft_sql", t, attempt=attempt, sql=draft.sql_query)

        t = time.time()
        try:
            sql = validate_sql(draft.sql_query)
        except GuardrailError as err:
            _step(steps, "validate", t, attempt=attempt, passed=False, error=str(err))
            result.sql, result.df = draft.sql_query, None
            result.message = f"Blocked by guardrail: {err}"
            result.refusal = {"code": "guardrail", "detail": str(err)}
            return result
        _step(steps, "validate", t, attempt=attempt, passed=True)

        t = time.time()
        try:
            df = execute(sql)
        except TimeoutError as err:  # a slow query is not retried
            _step(steps, "run", t, attempt=attempt, error=str(err))
            result.sql, result.df, result.message = sql, None, str(err)
            result.refusal = {"code": "timeout", "detail": str(err)}
            return result
        except Exception as err:  # SQL errors go back to the model once
            _step(steps, "run", t, attempt=attempt, error=str(err))
            hint = rule_checks(question, sql)
            user_message = _retry_message(question, sql, f"it failed with: {err}" + (f" {hint}" if hint else ""))
            last_sql, last_error = sql, str(err)
            continue
        df, cut = limit_rows(df)
        df, done = apply_masking(df, masked)
        _step(steps, "run", t, attempt=attempt, rows=len(df), truncated=cut, masked=done)
        result.sql, result.df, result.message = sql, df, ""
        result.truncated, result.masked = cut, done

        t = time.time()
        issue = rule_checks(question, sql)
        if issue:
            _step(steps, "check", t, attempt=attempt, passed=False, issue=issue, source="rule")
            result.check_passed = False
            user_message = _retry_message(question, sql, issue)
            last_issue = issue
            continue

        t = time.time()
        check = _parse(
            client, model, _check_prompt(metrics),
            f"Question: {question}\nSQL: {sql}\nFirst rows:\n{df.head(5).to_string(index=False)}",
            Check,
        )
        _step(steps, "check", t, attempt=attempt, passed=check.matches_definitions, issue=check.issue, source="model")
        result.check_passed = check.matches_definitions
        if check.matches_definitions:
            return result
        user_message = _retry_message(question, sql, check.issue)
        last_issue = check.issue

    if result.df is not None:
        result.message = f"Answer returned, but the definition check still flagged it: {last_issue}"
    else:
        result.sql, result.message = last_sql, f"The query failed: {last_error}"
    return result


def refusal_summary(log_path=LOG_PATH):
    """Counts of refused or blocked requests by code, read from refusal_log.jsonl next to the agent log."""
    path = Path(log_path).with_name("refusal_log.jsonl")
    counts = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                code = json.loads(line)["code"]
            except (ValueError, KeyError):
                continue
            counts[code] = counts.get(code, 0) + 1
    return counts


def _write_refusal(log_path, result):
    record = {"ts": datetime.now().isoformat(timespec="seconds"), "question": result.question, **result.refusal}
    try:
        with open(Path(log_path).with_name("refusal_log.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        pass


def _write_log(log_path, result):
    if not log_path:
        return
    if result.refusal:
        _write_refusal(log_path, result)
    record = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "question": result.question,
        "tool": result.tool,
        "sql": result.sql,
        "attempts": result.attempts,
        "check_passed": result.check_passed,
        "message": result.message,
        "usage": result.usage,
        "cost_usd": result.cost_usd,
        "latency_s": result.latency_s,
        "steps": result.steps,
    }
    try:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, default=str) + "\n")
    except OSError:
        pass  # logging must never break an answer
