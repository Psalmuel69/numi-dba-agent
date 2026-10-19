"""A read's evidence line says what it found ("1 row; cpu_percent=4, ..."),
not just "Completed.", so an investigation that ends without a conclusion
can still tell the DBA what its checks showed."""

from __future__ import annotations

import pytest

from numi.agent.orchestrator import _informative_evidence, _result_digest
from numi.agent.planner.actions import ProposeToolCall
from numi.common.models.tool import OperationType, ToolCallResponse, ToolCallStatus
from tests.unit.test_orchestrator_self_correction import (
    _FakeToolClient,
    _orchestrator,
    _state_and_investigation,
)


def test_no_rows_is_a_fact():
    assert _result_digest({"rows": []}) == "no rows"


def test_one_row_shows_its_short_values():
    row = {"cpu_percent": 4, "page_life_expectancy": 10, "note": None, "details": {"x": 1}}
    assert _result_digest({"rows": [row], "row_count": 1}) == "1 row; cpu_percent=4, page_life_expectancy=10"


def test_several_rows_show_the_count_and_the_first_rows_short_values():
    rows = [{"session_id": 53, "query_text": "SELECT " + "x" * 200, "wait_seconds": 71}, {"session_id": 54}]
    assert _result_digest({"rows": rows, "row_count": 12}) == "12 rows; first: session_id=53, wait_seconds=71"


def test_a_result_without_rows_has_no_digest():
    assert _result_digest({"affected": {"terminated": True}}) == ""
    assert _result_digest(None) == ""


def _read(tool_id: str) -> ProposeToolCall:
    return ProposeToolCall(tool_id=tool_id, arguments={}, target={}, reason="Checking.")


@pytest.mark.asyncio
async def test_a_confirmed_read_records_what_it_found():
    response = ToolCallResponse(
        status=ToolCallStatus.EXECUTED,
        message="Completed.",
        result={"rows": [{"connections": 25, "max_connections": 100}], "row_count": 1},
    )
    orchestrator = _orchestrator(_FakeToolClient(response))
    state, investigation = _state_and_investigation()
    await orchestrator._submit_and_relay(
        state,
        investigation,
        _read("database.get_health"),
        "test",
        "dba_l2@example.com",
        tool_operation_types={"database.get_health": OperationType.READ},
    )
    assert investigation.evidence[-1] == "database.get_health: 1 row; connections=25, max_connections=100"


def test_the_fallback_lists_observations_then_problems_then_results():
    evidence = [
        "database.get_health: 1 row; cpu_percent=4",
        "database.get_blocking_sessions: no rows",
        "database.get_top_queries: app_b could not be read (EXECUTION_FAILED): Query Store is off.",
        "(a draft conclusion was rejected: it named a table no check returned)",
        "database.update_statistics: Completed.",
        "CPU is low, so the slowness isn't CPU-bound.",
    ]
    assert _informative_evidence(evidence) == [
        "CPU is low, so the slowness isn't CPU-bound.",
        "app_b could not be read (EXECUTION_FAILED): Query Store is off.",
        "get_health: 1 row; cpu_percent=4",
        "get_blocking_sessions: no rows",
    ]
