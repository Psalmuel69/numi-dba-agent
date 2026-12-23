"""Structured Agent decisions (spec §35, §36).

Every decision the LLM makes is forced into one of these typed shapes and
validated with Pydantic before the Agent acts on it. There is no code path
where raw LLM text is parsed for an intent and executed directly — a
malformed or nonsensical completion fails validation and the Agent falls
back to asking the user for clarification, it never guesses.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter, field_validator


class AskClarification(BaseModel):
    action: Literal["ask_clarification"] = "ask_clarification"
    question: str


class ProposeToolCall(BaseModel):
    """The LLM's *proposal* only — tool_id and arguments are re-validated by
    the Gateway from scratch; this model just shapes what the Agent forwards
    as a request. The LLM cannot invent a tool_id outside the list of tools
    it was offered (see `agent.tool_client.ToolClient.available_tools`)."""

    action: Literal["propose_tool_call"] = "propose_tool_call"
    tool_id: str
    arguments: dict = Field(default_factory=dict)
    target: dict = Field(default_factory=dict)
    reason: str


class RecordObservation(BaseModel):
    action: Literal["record_observation"] = "record_observation"
    text: str


class Conclude(BaseModel):
    action: Literal["conclude"] = "conclude"
    summary: str
    likely_root_cause: str | None = None
    confidence: Literal["confirmed", "likely", "unable_to_confirm"] = "unable_to_confirm"
    recommendation: str | None = None
    recommended_tool_call: ProposeToolCall | None = None


AgentAction = Annotated[
    AskClarification | ProposeToolCall | RecordObservation | Conclude,
    Field(discriminator="action"),
]

agent_action_adapter: TypeAdapter = TypeAdapter(AgentAction)


class CritiqueVerdict(BaseModel):
    """A second, independent LLM opinion on a draft Conclude: does it follow
    from the evidence, or is it a leap? Unlike `_ungrounded_identifiers`
    (which only catches a named fabrication) and `pending_verification`
    (which only catches a missing re-check after a write), this catches a
    conclusion that names nothing fabricated and has nothing pending but
    still doesn't follow from what was found."""

    sound: bool
    issue: str | None = None


_META_COMMANDS = frozenset(
    {"help", "status", "servers", "playbooks", "catalog", "discover"}
    | {"approve", "reject", "models", "approvers"}
)


class IntentExtraction(BaseModel):
    """First-pass classification of an incoming message (spec §6, §39)."""

    is_dba_task: bool
    is_greeting_or_chitchat: bool = False
    database_hint: str | None = None
    # A Literal (not the Environment enum) so the generated JSON schema is a
    # flat {"enum": [...]}, never the $defs/$ref an Enum class produces:
    # Gemini's function-calling schema subset supports neither. Unconstrained,
    # a model writes values like "dev" that DatabaseTarget rejects, which
    # reads to the DBA as an unexplained, repeated INVALID_TARGET.
    environment_hint: Literal["development", "uat", "production"] | None = None
    # Whatever the DBA called the server: a registered id/alias, or as often
    # an informal abbreviation, nickname or IP fragment not in the
    # known-servers list. Only ever taken from what the DBA wrote. Carries
    # no authority: the Gateway re-resolves and validates it (with the fuzzy
    # and host matching in ServerRegistry.find_candidates) and asks the DBA
    # to disambiguate rather than guess.
    instance_hint: str | None = None
    # A request for one of the agent's own utility actions, in the DBA's
    # own words (never a slash command required). `instance_hint` doubles
    # as the target server id for "catalog"/"discover" when one is named.
    # None for a DBA investigation request or unrelated chitchat. "models"
    # and "approvers" cover questions like "who can approve requests from
    # you?" (see orchestrator._handle_meta_command and llm/base.py's
    # _INTENT_SYSTEM).
    meta_command: (
        Literal[
            "help",
            "status",
            "servers",
            "playbooks",
            "catalog",
            "discover",
            "approve",
            "reject",
            "models",
            "approvers",
        ]
        | None
    ) = None
    # SQL to read ("review") or to write ("write") from the text alone
    # (agent.sql_assist), in whatever words the DBA used. None for
    # anything about a live server, including a query slow there.
    sql_request: Literal["review", "write"] | None = None
    # A maintenance request in the DBA's own words: "advice" (what a server
    # needs), "schedule" (set some up), "list" (the schedules), or
    # pause/resume/cancel an existing schedule.
    maintenance: Literal["advice", "schedule", "list", "pause", "resume", "cancel"] | None = None
    # True when that SQL is in the recent conversation, not this message
    # ("rewrite that query safely").
    uses_earlier_sql: bool = False
    # A question about what Numi already said or found ("is that something to
    # worry about?"), answered from the conversation without new checks.
    discusses_earlier: bool = False
    # The playbook whose scenario fits an investigation request, by id from
    # the list in the prompt. Checked against the library: an unknown id is
    # ignored. The keyword match (agent.playbooks.library) still goes first.
    playbook_id: str | None = None
    problem_summary: str = ""

    @field_validator("meta_command", mode="before")
    @classmethod
    def _unknown_meta_command_is_none(cls, value):
        """Found live: a model sometimes copies another field's value here
        (`"maintenance"`, `"schedule"`). That only means "no utility
        command", not an unusable answer worth a retry."""
        return value if value in _META_COMMANDS else None

