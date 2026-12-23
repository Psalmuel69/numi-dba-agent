"""Writing and reviewing SQL from the text alone (agent.sql_assist): asked
to write a query, Numi doesn't ask which environment to check; asked to
review a script before running it on production, it reads the script and
doesn't connect to production."""

from __future__ import annotations

import pytest

from numi.agent import sql_assist
from numi.agent.sql_assist import classify, extract_sql, guess_dialect, static_review
from tests.unit.test_live_slack_run_fixes import _orchestrator, _say

PROD_SCRIPT = (
    "Review this script before I run it on production: UPDATE dbo.Customers SET Status = 0; "
    "DELETE FROM dbo.Orders WHERE OrderDate < GETDATE();"
)

# --- routing: narrow, and never steals an investigation ---------------------------------


@pytest.mark.parametrize(
    ("message", "kind"),
    [
        (PROD_SCRIPT, "review"),
        ("Is this safe to run? DELETE FROM dbo.Logs WHERE CreatedAt < '2024-01-01'", "review"),
        ("optimize this query: SELECT * FROM orders WHERE YEAR(created) = 2024", "review"),
        ("review this:\n```sql\nselect id from t where x = 1\n```", "review"),
        ("Write a T-SQL script that lists the 10 largest tables with their row counts.", "write"),
        ("give me a query to find blocked sessions in postgres", "write"),
        ("Can you write a stored procedure that archives orders older than a year?", "write"),
        # Investigations and actions stay exactly as they were.
        ("Check blocking on postgres-dev-02", None),
        (
            "This query is slow on sqlserver-dev-01 in AdventureWorks2019: SELECT SalesOrderID, OrderQty "
            "FROM Sales.SalesOrderDetail WHERE CarrierTrackingNumber = '4911-403C-98'. "
            "Why, and what should we do?",
            None,
        ),
        ("show me the slow queries on sqlserver-dev-01", None),
        ("Kill the head blocking session on postgres-dev-02.", None),
        ("Update statistics on Person.Person in AdventureWorks2019 on sqlserver-dev-01", None),
        ("create an index on Sales.SalesOrderDetail (CarrierTrackingNumber) on sqlserver-dev-01", None),
        ("Can you review the incidents from last week?", None),
        ("select the best server for reporting", None),
    ],
)
def test_only_explicit_write_or_review_requests_are_routed_here(message, kind):
    assert classify(message) == kind


def test_the_script_is_extracted_from_prose_or_a_code_block():
    assert extract_sql(PROD_SCRIPT).startswith("UPDATE dbo.Customers SET Status = 0;")
    assert extract_sql("please review:\n```sql\nSELECT 1 FROM t\n```") == "SELECT 1 FROM t"
    assert extract_sql("no sql here at all") is None


@pytest.mark.parametrize(
    ("text", "dialect"),
    [
        (PROD_SCRIPT, "tsql"),
        ("select now()::date, x from t where name ilike 'a%'", "postgres"),
        ("SELECT `id` FROM `orders` LIMIT 5 -- MySQL", "mysql"),
        ("select id from t", None),
    ],
)
def test_the_engine_is_guessed_from_the_text(text, dialect):
    assert guess_dialect(text) == dialect


# --- static checks: deterministic, so they hold even without an LLM ---------------------


def _severities(sql, dialect="tsql"):
    return [(f.severity, f.text) for f in static_review(sql, dialect)]


def test_the_live_production_script_is_flagged():
    findings = _severities(extract_sql(PROD_SCRIPT))
    assert findings[0][0] == "CRITICAL" and "UPDATE dbo.Customers has no WHERE clause" in findings[0][1]
    assert any(s == "HIGH" and "`OrderDate < GETDATE()` matches every existing row" in t for s, t in findings)
    assert any(s == "MEDIUM" and "no transaction" in t for s, t in findings)


@pytest.mark.parametrize(
    ("sql", "dialect", "severity", "fragment"),
    [
        ("DELETE FROM dbo.Logs", "tsql", "CRITICAL", "removes every row"),
        ("TRUNCATE TABLE dbo.Logs", "tsql", "CRITICAL", "TRUNCATE TABLE dbo.Logs"),
        ("DROP TABLE dbo.Old", "tsql", "CRITICAL", "permanently removes"),
        ("update t set a = 1 where 1 = 1", "postgres", "HIGH", "always true"),
        ("delete from orders where created_at < now()", "postgres", "HIGH", "dated before now"),
        ("SELECT a FROM t WHERE b = NULL", "tsql", "HIGH", "IS NULL"),
        ("SELECT a FROM t WITH (NOLOCK)", "tsql", "MEDIUM", "NOLOCK"),
        ("SELECT a FROM t WHERE n LIKE '%son'", "tsql", "MEDIUM", "starts with a wildcard"),
        ("SELECT a FROM t WHERE YEAR(d) = 2024", "tsql", "MEDIUM", "applies a function to a column"),
        ("ALTER TABLE t ADD c INT", "tsql", "MEDIUM", "schema change"),
        ("SELECT * FROM t", "tsql", "LOW", "SELECT *"),
    ],
)
def test_dangerous_patterns(sql, dialect, severity, fragment):
    assert any(s == severity and fragment in t for s, t in _severities(sql, dialect))


def test_a_clean_query_and_a_wrapped_change_raise_nothing_serious():
    assert _severities("select count(*) from orders where id > 5", "postgres") == []
    wrapped = "BEGIN TRANSACTION; UPDATE t SET a = 1 WHERE id = 7; DELETE FROM u WHERE id = 7; COMMIT;"
    assert not any(s in ("CRITICAL", "HIGH") or "no transaction" in t for s, t in _severities(wrapped))


# --- the chat flow ------------------------------------------------------------------------


class _SqlLLM:
    def __init__(self, *, fail=False):
        self.calls = []
        self.fail = fail

    async def sql_assist(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("provider down")
        return "```sql\nSELECT 1;\n```\nNotes: assumed defaults."


def _with_llm(llm, **client_kwargs):
    from numi.agent.llm.registry import LLMRegistry

    orchestrator = _orchestrator(**client_kwargs)
    orchestrator._llm_registry = LLMRegistry.for_testing(llm)
    return orchestrator


@pytest.mark.asyncio
async def test_a_review_reads_the_script_and_never_touches_a_server():
    # _orchestrator()'s tool client has no submit(): any tool call would raise.
    llm = _SqlLLM()
    reply = await _say(_with_llm(llm), PROD_SCRIPT)
    assert "Script review" in reply.text and "SQL Server (T-SQL)" in reply.text
    assert "CRITICAL" in reply.text and "has no WHERE clause" in reply.text
    assert "didn't connect to any server or run anything" in reply.text
    [call] = llm.calls
    assert call["mode"] == "review" and "UPDATE dbo.Customers" in call["sql"]
    assert any("no WHERE clause" in f for f in call["findings"])


@pytest.mark.asyncio
async def test_a_review_still_gives_the_static_checks_when_the_llm_is_down():
    reply = await _say(_with_llm(_SqlLLM(fail=True)), PROD_SCRIPT)
    assert "has no WHERE clause" in reply.text and "LLM is unavailable" in reply.text


@pytest.mark.asyncio
async def test_writing_sql_asks_for_the_engine_once_then_answers():
    llm = _SqlLLM()
    orchestrator = _with_llm(llm)
    first = await _say(orchestrator, "Write a query that lists the 10 largest tables with their row counts.")
    assert first.status == "clarification" and "Which engine" in first.text
    second = await _say(orchestrator, "SQL Server")
    assert "🧾 **SQL** — SQL Server (T-SQL)" in second.text and "didn't run it" in second.text
    assert llm.calls[0]["mode"] == "write" and "10 largest tables" in llm.calls[0]["request"]


@pytest.mark.asyncio
async def test_a_named_server_gives_the_engine():
    llm = _SqlLLM()
    orchestrator = _with_llm(llm, servers=[{"id": "sqlserver-dev-01", "platform": "sqlserver"}])
    reply = await _say(orchestrator, "Write a query for sqlserver-dev-01 that shows the 5 biggest indexes.")
    assert "SQL Server (T-SQL)" in reply.text and llm.calls[0]["dialect"] == "SQL Server (T-SQL)"


def test_an_answer_never_claims_it_ran():
    assert "didn't connect to any server or run anything" in sql_assist.NOT_RUN


# --- a query quoted inside a question (for investigations) ----------------------


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            "on mysql-dev-01, this query is slow: SELECT * FROM orders WHERE customer_id = 4242. why?",
            "SELECT * FROM orders WHERE customer_id = 4242",
        ),
        (
            "why is SELECT name FROM customers WHERE email LIKE '%x%' slow on postgres-dev-02",
            "SELECT name FROM customers WHERE email LIKE '%x%'",
        ),
        ("the delete from audit_events is taking forever on mysql-dev-01", "delete from audit_events"),
        (
            "slow on sqlserver-dev-01: "
            "```select top 10 * from Sales.SalesOrderDetail where ProductID = 870```",
            "select top 10 * from Sales.SalesOrderDetail where ProductID = 870",
        ),
    ],
)
def test_a_query_quoted_in_prose_is_found(message, expected):
    assert sql_assist.find_named_query(message) == expected


@pytest.mark.parametrize(
    "message",
    [
        "queries are slow on dev-mysql",
        "select statement timing out on mysql-dev-01, can you check?",
        "check the health of mysql-dev-01",
    ],
)
def test_prose_alone_has_no_named_query(message):
    assert sql_assist.find_named_query(message) is None


# --- any wording: the intent pass routes what classify() doesn't know -------------------

CORRECT_THIS = (
    "Correct this query\n\nSELECT e.employee_id, e.first_name, d.department_name\n"
    "FROM employees e\nLEFT JOIN departments d ON e.dept_id = d.department_id\n"
    "WHERE d.department_id = 1;"
)


class _IntentSqlLLM(_SqlLLM):
    def __init__(self, intent):
        super().__init__()
        self.intent = intent

    async def extract_intent(self, *args, **kwargs):
        return self.intent


@pytest.mark.asyncio
async def test_a_review_in_any_words_reads_the_query_instead_of_investigating():
    from numi.agent.planner.actions import IntentExtraction

    assert classify(CORRECT_THIS) is None  # no keyword: only the intent pass can route it
    llm = _IntentSqlLLM(IntentExtraction(is_dba_task=True, sql_request="review"))
    reply = await _say(_with_llm(llm), CORRECT_THIS)
    assert "Script review" in reply.text and "didn't connect to any server" in reply.text
    assert llm.calls[0]["mode"] == "review" and "LEFT JOIN departments" in llm.calls[0]["sql"]


@pytest.mark.asyncio
async def test_a_review_intent_without_sql_in_the_message_is_not_a_review():
    from numi.agent.planner.actions import IntentExtraction

    llm = _IntentSqlLLM(IntentExtraction(is_dba_task=True, sql_request="review"))
    orchestrator = _with_llm(llm)
    assert await orchestrator._maybe_sql_assist_from_intent(
        orchestrator._context.get_or_create("c", "slack", "", "U123"),
        llm.intent,
        "Can you review the incidents from last week?",
    ) is None
    assert llm.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "is_sql"),
    [
        # Live: both came back as SQL to run by hand.
        ("update statistics on the orders table in numi-test", False),
        ("rebuild the orders_status_idx index on orders in numi-test", False),
        ("what are the tables in numi-test and their sizes?", False),
        ("how would I list duplicate emails on numi-test?", True),
        ("a query to find duplicate emails on numi-test", True),
        ("rebuild the orders_status_idx index on orders in postgres", True),  # no server named
    ],
)
async def test_work_on_a_named_server_is_an_action_not_sql_to_write(message, is_sql):
    from numi.agent.planner.actions import IntentExtraction

    llm = _IntentSqlLLM(IntentExtraction(is_dba_task=True, sql_request="write"))
    orchestrator = _with_llm(llm, servers=[{"id": "numi-test", "platform": "postgresql"}])
    state = orchestrator._context.get_or_create("c", "slack", "", "U123")
    reply = await orchestrator._maybe_sql_assist_from_intent(state, llm.intent, message)
    assert (reply is not None) == is_sql


def test_a_request_for_the_tables_gets_the_tables():
    from numi.agent.context_manager import InvestigationState
    from numi.agent.orchestrator import AgentOrchestrator
    from numi.agent.planner.actions import Conclude

    rows = [{"schema_name": "public", "table_name": "orders", "row_estimate": 200000, "size_bytes": 24117248}]
    rows += [{"schema_name": "public", "table_name": f"t{i}", "row_estimate": 0} for i in range(30)]
    actions = [{"tool_id": "database.get_tables", "result": {"rows": rows}}]
    conclusion = Conclude(summary="The tables have been listed.")

    asked = InvestigationState("i", "List the tables and their sizes.", actions=actions)
    text = AgentOrchestrator._format_report(asked, conclusion)
    assert "• `public.orders` — 23.0 MB, ~200,000 rows" in text and "…and 1 more" in text

    other = InvestigationState("i", "The server is slow.", actions=actions)
    assert AgentOrchestrator._format_report(other, conclusion) == "Summary: The tables have been listed."


# --- a follow-up about SQL from earlier in the conversation ------------------------------

TSQL_REVIEW = (
    "review this query.\nUSE AdventureWorks2019;\nGO\nSELECT TOP (100000) soh.SalesOrderID, p1.Name\n"
    "FROM Sales.SalesOrderHeader soh\nINNER JOIN Sales.SalesOrderDetail sod ON soh.SalesOrderID = "
    "sod.SalesOrderID\nINNER JOIN Production.Product p1 ON sod.ProductID = p1.ProductID\n"
    "CROSS JOIN Production.Product p2\nORDER BY NEWID();"
)


class _ConversationLLM(_SqlLLM):
    """Answers the intent pass per message, and records what it was shown."""

    def __init__(self, intents):
        super().__init__()
        self.intents = intents
        self.histories = []

    async def extract_intent(self, message, *args, history="", **kwargs):
        self.histories.append(history)
        return self.intents[message]


@pytest.mark.asyncio
async def test_rewrite_that_query_uses_the_query_just_reviewed_without_asking_the_engine():
    from numi.agent.planner.actions import IntentExtraction

    follow_up = "rewrite that query safely and optimally"
    llm = _ConversationLLM(
        {follow_up: IntentExtraction(is_dba_task=True, sql_request="write", uses_earlier_sql=True)}
    )
    orchestrator = _with_llm(llm)
    await _say(orchestrator, TSQL_REVIEW)
    reply = await _say(orchestrator, follow_up)

    assert reply.status == "ok" and "Which engine" not in reply.text
    assert "SQL Server (T-SQL)" in reply.text
    rewrite = llm.calls[-1]
    assert rewrite["mode"] == "write" and "CROSS JOIN Production.Product p2" in rewrite["request"]
    assert "rewrite that query" in rewrite["request"]
    # The intent pass saw the earlier exchange.
    assert "CROSS JOIN" in llm.histories[-1] and "Script review" in llm.histories[-1]


@pytest.mark.asyncio
async def test_a_new_write_request_with_no_earlier_sql_still_asks_the_engine():
    from numi.agent.planner.actions import IntentExtraction

    message = "how would I list duplicate emails in customers"
    llm = _ConversationLLM({message: IntentExtraction(is_dba_task=True, sql_request="write")})
    reply = await _say(_with_llm(llm), message)
    assert reply.status == "clarification" and "Which engine" in reply.text


def test_history_is_kept_short_and_survives_a_restart():
    from numi.agent.context_manager import HISTORY_TURNS, ConversationState, remember_turn
    from numi.agent.context_store import state_from_json, state_to_json

    state = ConversationState("c", "slack", "", "U1")
    for i in range(20):
        remember_turn(state, f"question {i}", "x" * 10_000)
    assert len(state.history) == HISTORY_TURNS
    assert state.history[-1]["role"] == "numi" and len(state.history[-1]["text"]) <= 3000
    assert state_from_json(state_to_json(state)).history == state.history
