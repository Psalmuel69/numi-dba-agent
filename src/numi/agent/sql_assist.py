"""Writing and reviewing SQL from the text alone.

Every DBA message used to be handled as an investigation of a live server.
Found live: asked to *write* a query, Numi asked which environment to
check; asked to *review* a script before running it on production
(`UPDATE dbo.Customers SET Status = 0; DELETE FROM dbo.Orders WHERE
OrderDate < GETDATE();`), it tried to connect to production and never read
the script.

This mode answers from the text alone. It never calls a tool, never
connects to a server and never runs anything. A review starts with
deterministic static checks (sqlglot), so the dangerous patterns — an
UPDATE or DELETE with no WHERE, a predicate that matches every row, DROP /
TRUNCATE — are flagged even when no LLM is available; the LLM then explains
them and suggests a safer version.

Routing is deliberately narrow (`classify`): only an explicit request to
write SQL, or SQL in the message together with an explicit request to look
at it ("review", "is this safe", "before I run it", "optimize this"), comes
here. Anything else — including "this query is slow on <server>, why?" —
stays an investigation, exactly as before.
"""

from __future__ import annotations

import dataclasses
import re
from typing import Any

import sqlglot
from sqlglot import exp

# --- routing ---------------------------------------------------------------

_REVIEW_INTENT = re.compile(
    r"\b(?:review|sanity[- ]?check|look over|look at this"
    r"|check (?:this|my|the following|the script|the query)"
    r"|is (?:this|it) (?:safe|ok|okay|correct|right|fine|good)|before (?:i|we) run"
    r"|anything wrong|what'?s wrong with|explain (?:this|what this)"
    r"|(?:optimi[sz]e|improve|rewrite|tune|fix) (?:this|my|the following|the query|the script))\b",
    re.IGNORECASE,
)
# Only verbs that clearly ask for SQL to be written ("show me the slow
# queries on <server>" is an investigation, not a request to write SQL).
_WRITE_INTENT = re.compile(
    r"\b(?:write|generate|draft|compose|craft|give me|can you (?:write|make)|i need)\b"
    r"[^.?!\n]{0,60}?\b(?:query|queries|script|sql|t-?sql|statement|stored procedure|procedure"
    r"|function|trigger|view|ddl|dml)\b",
    re.IGNORECASE,
)
_SQL_START = re.compile(
    r"\b(?:select|update|delete|insert|merge|with|create|alter|drop|truncate|exec|execute|begin|declare)\b",
    re.IGNORECASE,
)
# A real statement has at least one of these; prose that merely starts with
# "select" or "update" usually doesn't.
_SQL_STRUCTURE = re.compile(
    r"\b(?:from|set|into|table|values|where|join|procedure|index|view|database|tran(?:saction)?)\b|;|\(",
    re.IGNORECASE,
)
_CODE_FENCE = re.compile(r"```(?:sql|tsql|pgsql|postgres|mysql)?\s*\n?(.*?)```", re.IGNORECASE | re.DOTALL)


def classify(message: str) -> str | None:
    """ "write", "review", or None (not for this mode)."""
    sql = extract_sql(message)
    if sql and _REVIEW_INTENT.search(message):
        return "review"
    if not sql and _WRITE_INTENT.search(message):
        return "write"
    return None


def extract_sql(message: str) -> str | None:
    """The SQL in a message: a code block, or the text from the first
    statement keyword on, if it parses as SQL."""
    fenced = _CODE_FENCE.search(message)
    if fenced and fenced.group(1).strip():
        return fenced.group(1).strip()
    for match in _SQL_START.finditer(message):
        candidate = message[match.start() :].strip()
        if not _SQL_STRUCTURE.search(candidate):
            continue
        for read in (None, "tsql", "postgres", "mysql"):
            try:
                statements = [s for s in sqlglot.parse(candidate, read=read) if s is not None]
            except Exception:  # noqa: BLE001 — not SQL from here; try the next keyword
                continue
            if statements and not all(isinstance(s, exp.Alias | exp.Column) for s in statements):
                return candidate
    return None


def find_named_query(message: str, *, max_words: int = 80) -> str | None:
    """A SQL statement quoted inside prose, e.g. "this is slow: SELECT * FROM
    orders WHERE customer_id = 42. why?", which extract_sql misses because
    the whole tail must parse. The longest run of words from a statement
    keyword that parses as SQL with real structure. For telling an
    investigation exactly which query a DBA means; script mode keeps
    extract_sql."""
    whole = extract_sql(message)
    if whole:
        return whole
    for match in _SQL_START.finditer(message):
        words = message[match.start() :].split()[:max_words]
        for end in range(len(words), 1, -1):
            candidate = " ".join(words[:end]).rstrip(".?!,;:")
            if not _SQL_STRUCTURE.search(candidate):
                break  # shorter candidates can't regain FROM / SET / INTO
            if candidate.split()[-1].lower() in _PROSE_TAIL_WORDS:
                continue  # "delete from t is ..." would parse "is" as an alias
            if _parses_as_statement(candidate):
                return candidate
    return None


_PROSE_TAIL_WORDS = frozenset(
    "is are was were be being been has have had takes taking took keeps keep runs running ran "
    "slow slower fast hangs hanging times timing on in at for and or but so why when how what which "
    "it its this that these those".split()
)


def _parses_as_statement(candidate: str) -> bool:
    for read in (None, "tsql", "postgres", "mysql"):
        try:
            statements = [s for s in sqlglot.parse(candidate, read=read) if s is not None]
        except Exception:  # noqa: BLE001 — not SQL in this dialect
            continue
        if statements and not all(isinstance(s, exp.Alias | exp.Column) for s in statements):
            return True
    return False


# --- dialect -----------------------------------------------------------------

DIALECT_LABELS = {"tsql": "SQL Server (T-SQL)", "postgres": "PostgreSQL", "mysql": "MySQL / MariaDB"}
_PLATFORM_DIALECT = {"sqlserver": "tsql", "postgresql": "postgres", "mysql": "mysql", "mariadb": "mysql"}
_DIALECT_MARKERS = {
    "tsql": re.compile(
        r"\bGETDATE\(|\bSYSDATETIME\(|\bGETUTCDATE\(|\bTOP\s*\(?\d|\bNVARCHAR\b|\bdbo\.|\bNOLOCK\b"
        r"|\bIDENTITY\s*\(|\bT-?SQL\b|\bSQL ?Server\b|\bsys\.\w+|\bmssql\b|\bBEGIN TRAN\b|\bN'",
        re.IGNORECASE,
    ),
    "postgres": re.compile(
        r"::\w+|\bILIKE\b|\bRETURNING\b|\bnow\(\)|\bpg_\w+|\bPostgre(?:s|SQL)\b|\bserial\b|\$\$|\bjsonb\b",
        re.IGNORECASE,
    ),
    "mysql": re.compile(
        r"`\w+`|\bAUTO_INCREMENT\b|\bMySQL\b|\bMariaDB\b|\bSHOW (?:TABLES|PROCESSLIST)\b|\bIFNULL\(",
        re.IGNORECASE,
    ),
}


def guess_dialect(text: str) -> str | None:
    scores = {d: len(r.findall(text)) for d, r in _DIALECT_MARKERS.items()}
    best = max(scores, key=lambda d: scores[d])
    return best if scores[best] and list(scores.values()).count(scores[best]) == 1 else None


def dialect_for_platform(platform: str | None) -> str | None:
    return _PLATFORM_DIALECT.get((platform or "").lower())


def engine_from_reply(message: str) -> str | None:
    """The dialect named in a short reply ("SQL Server", "postgres", ...)."""
    text = message.lower()
    if re.search(r"sql ?server|mssql|t-?sql|azure sql", text):
        return "tsql"
    if re.search(r"postgres|pg\b|psql", text):
        return "postgres"
    if re.search(r"mysql|maria", text):
        return "mysql"
    return None


# --- static review ------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Finding:
    severity: str  # CRITICAL / HIGH / MEDIUM / LOW / INFO
    text: str


_SEVERITY_ORDER = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "INFO": 4}
_NOW_TYPES = tuple(
    getattr(exp, n)
    for n in ("CurrentTimestamp", "CurrentDate", "CurrentDatetime", "CurrentTime")
    if hasattr(exp, n)
)
_WRITES = (exp.Update, exp.Delete, exp.Insert, exp.Merge)


def static_review(sql: str, dialect: str | None) -> list[Finding]:
    try:
        statements = [s for s in sqlglot.parse(sql, read=dialect) if s is not None]
    except Exception:  # noqa: BLE001
        return [Finding("INFO", "Couldn't parse the script fully, so the static checks were skipped.")]
    findings: list[Finding] = []
    writes = 0
    has_transaction = any(isinstance(s, exp.Transaction) for s in statements)
    for st in statements:
        table = _table_name(st)
        if isinstance(st, exp.Update | exp.Delete):
            writes += 1
            verb = "UPDATE" if isinstance(st, exp.Update) else "DELETE FROM"
            where = st.args.get("where")
            if where is None:
                effect = "changes every row in" if isinstance(st, exp.Update) else "removes every row from"
                findings.append(
                    Finding("CRITICAL", f"{verb} {table} has no WHERE clause: it {effect} the table.")
                )
            else:
                broad = _matches_everything(where.this, dialect)
                if broad:
                    findings.append(Finding("HIGH", f"{verb} {table}: {broad}"))
        elif isinstance(st, exp.Insert | exp.Merge):
            writes += 1
        elif isinstance(st, exp.TruncateTable):
            findings.append(
                Finding(
                    "CRITICAL", f"TRUNCATE TABLE {table} removes every row and can't be undone row by row."
                )
            )
        elif isinstance(st, exp.Drop):
            kind = str(st.args.get("kind") or "object").upper()
            findings.append(Finding("CRITICAL", f"DROP {kind} {table} permanently removes it and its data."))
        elif isinstance(st, exp.Alter):
            findings.append(
                Finding(
                    "MEDIUM",
                    f"ALTER on {table} is a schema change: it can lock the table; "
                    "run it in a maintenance window.",
                )
            )
        findings.extend(_query_shape_findings(st, dialect))
    if writes > 1 and not has_transaction:
        findings.append(
            Finding(
                "MEDIUM",
                f"{writes} statements change data with no transaction: wrap them in one, "
                "check the row counts, then COMMIT (or ROLLBACK).",
            )
        )
    unique = list(dict.fromkeys(findings))
    return sorted(unique, key=lambda f: _SEVERITY_ORDER.get(f.severity, 9))


def _matches_everything(condition: exp.Expression, dialect: str | None) -> str | None:
    if isinstance(condition, exp.LT | exp.LTE | exp.GT | exp.GTE):
        left, right = condition.this, condition.expression
        column_lt_now = (
            isinstance(condition, exp.LT | exp.LTE) and _is_now(right) and isinstance(left, exp.Column)
        )
        now_gt_column = (
            isinstance(condition, exp.GT | exp.GTE) and _is_now(left) and isinstance(right, exp.Column)
        )
        if column_lt_now or now_gt_column:
            return (
                f"the condition `{condition.sql(dialect=dialect)}` matches every existing row "
                "dated before now — effectively the whole table. Did you mean a fixed cut-off, "
                "e.g. older than 90 days?"
            )
    if isinstance(condition, exp.EQ) and condition.this == condition.expression:
        return f"the condition `{condition.sql(dialect=dialect)}` is always true, so it matches every row."
    if isinstance(condition, exp.Boolean) and condition.this:
        return "the condition is always true, so it matches every row."
    return None


def _is_now(node: exp.Expression) -> bool:
    return isinstance(node, _NOW_TYPES) or (
        isinstance(node, exp.Anonymous)
        and str(node.this).upper() in {"GETDATE", "SYSDATETIME", "GETUTCDATE", "NOW"}
    )


def _query_shape_findings(st: Any, dialect: str | None) -> list[Finding]:
    out: list[Finding] = []
    if isinstance(st, exp.Select) and any(isinstance(e, exp.Star) for e in st.expressions):
        out.append(Finding("LOW", "SELECT * returns every column: name the columns you need."))
    for hint in st.find_all(exp.WithTableHint) if hasattr(exp, "WithTableHint") else ():
        if "NOLOCK" in hint.sql().upper():
            out.append(
                Finding(
                    "MEDIUM",
                    "NOLOCK reads uncommitted data: results can be wrong (missed or duplicated rows).",
                )
            )
    for eq in st.find_all(exp.EQ, exp.NEQ):
        if isinstance(eq.expression, exp.Null) or isinstance(eq.this, exp.Null):
            out.append(
                Finding(
                    "HIGH", f"`{eq.sql(dialect=dialect)}` is never true: compare with IS NULL / IS NOT NULL."
                )
            )
    for like in st.find_all(exp.Like, exp.ILike):
        pattern = like.expression
        if isinstance(pattern, exp.Literal) and str(pattern.this).startswith("%"):
            out.append(
                Finding(
                    "MEDIUM",
                    f"`{like.sql(dialect=dialect)}` starts with a wildcard, so no index can be used.",
                )
            )
    where = st.args.get("where")
    if where is not None:
        for cmp in where.find_all(exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE):
            side = cmp.this
            if isinstance(side, exp.Func) and not isinstance(side, exp.Connector) and side.find(exp.Column):
                out.append(
                    Finding(
                        "MEDIUM",
                        f"`{cmp.sql(dialect=dialect)}` applies a function to a column, so an index "
                        "on it can't be used: compare the bare column to a range instead.",
                    )
                )
    if isinstance(st, exp.Insert) and not isinstance(st.this, exp.Schema):
        out.append(Finding("LOW", "INSERT without a column list breaks if the table's columns change."))
    return out


def _table_name(st: Any) -> str:
    table = st.find(exp.Table)
    return table.sql() if table is not None else "the target"


def format_findings(findings: list[Finding]) -> str:
    icons = {"CRITICAL": "🔴", "HIGH": "🟠", "MEDIUM": "🟡", "LOW": "⚪", "INFO": "ℹ️"}
    if not findings:
        return "• No dangerous patterns found by the static checks."
    return "\n".join(f"• {icons.get(f.severity, '•')} **{f.severity}**: {f.text}" for f in findings)


# --- the reply ------------------------------------------------------------------

NOT_RUN = "_Numi read this only — it didn't connect to any server or run anything._"
WROTE_NOT_RUN = "_Numi wrote this but didn't run it — review and test it before use._"
_LLM_DOWN_REVIEW = "_The LLM is unavailable right now — the static checks above still apply._"


async def answer(kind: str, message: str, *, llm, dialect: str | None) -> str:
    label = DIALECT_LABELS.get(dialect or "", "dialect not stated")
    if kind == "review":
        sql = extract_sql(message) or message
        findings = static_review(sql, dialect)
        notes = await _ask(llm, "review", message, sql, dialect, findings)
        return (
            f"🧾 **Script review** — {label}\n\n**Static checks**\n{format_findings(findings)}\n\n"
            f"**Review**\n{notes or _LLM_DOWN_REVIEW}"
            f"\n\n{NOT_RUN}"
        )
    text = await _ask(llm, "write", message, None, dialect, [])
    if not text:
        return "I couldn't write that right now — the LLM is unavailable. Try again in a moment."
    return f"🧾 **SQL** — {label}\n\n{text}\n\n{WROTE_NOT_RUN}"


async def _ask(llm, mode, message, sql, dialect, findings) -> str:
    if llm is None:
        return ""
    try:
        return (
            await llm.sql_assist(
                mode=mode,
                request=message,
                sql=sql,
                dialect=DIALECT_LABELS.get(dialect or "", "not stated"),
                findings=[f"{f.severity}: {f.text}" for f in findings],
            )
            or ""
        ).strip()
    except Exception:  # noqa: BLE001 — the static checks still go out
        return ""
