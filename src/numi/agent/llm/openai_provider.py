"""OpenAI provider, and DeepSeek (which speaks the same wire protocol) —
spec §34."""

from __future__ import annotations

import json
from typing import Any

from numi.agent.llm.base import StructuredLLMProvider

_OPENAI_DEFAULT_MODEL = "gpt-4o"
_DEEPSEEK_DEFAULT_MODEL = "deepseek-chat"

_OPENAI_KNOWN = ["gpt-4o", "gpt-4o-mini", "gpt-4.1", "o3", "o4-mini"]
_DEEPSEEK_KNOWN = ["deepseek-chat", "deepseek-reasoner"]


class OpenAILLMProvider(StructuredLLMProvider):
    provider_name = "openai"
    _default_model = _OPENAI_DEFAULT_MODEL
    _base_url: str | None = None
    _known_models = _OPENAI_KNOWN

    def __init__(self, api_key: str, model: str = ""):
        super().__init__(model or self._default_model)
        self._api_key = api_key
        self._client = None
        # Newer models (gpt-5.x and the o1/o3/o4 reasoning family) reject the
        # legacy `max_tokens` param ("Use 'max_completion_tokens' instead"),
        # while older ones (gpt-4o, gpt-3.5-turbo, DeepSeek's models) still
        # expect it. Learned once per provider instance on the first call
        # rather than probed up front: no doubled request for an older model,
        # and one failed attempt for a newer one, not every call.
        self._max_tokens_param = "max_tokens"
        # A second quirk of the reasoning-model family: function/tool calls
        # are rejected with the default reasoning effort ("Function tools
        # with reasoning_effort are not supported ... set reasoning_effort to
        # 'none'"), only when `tools=` is present. Learned once, like
        # `_max_tokens_param` above, and kept as a dict of extra kwargs so a
        # future quirk has an obvious place to land.
        self._learned_extra_kwargs: dict[str, Any] = {}
        # Third quirk, same self-correcting shape: tool calls are sent with
        # `parallel_tool_calls=False` (see `_call_tool`) unless this model
        # has already rejected that parameter once.
        self._accepts_parallel_tool_calls_param = True

    def _get_client(self):
        if self._client is None:
            import openai

            kwargs: dict[str, Any] = {"api_key": self._api_key}
            if self._base_url:
                kwargs["base_url"] = self._base_url
            self._client = openai.AsyncOpenAI(**kwargs)
        return self._client

    async def _create_completion(self, client, *, max_tokens: int, **kwargs: Any):
        import openai

        async def _attempt():
            return await client.chat.completions.create(
                **kwargs,
                **{self._max_tokens_param: max_tokens},
                **self._learned_extra_kwargs,
            )

        try:
            return await _attempt()
        except openai.BadRequestError as exc:
            message = str(exc)
            learned_something = False
            if self._max_tokens_param == "max_tokens" and "max_completion_tokens" in message:
                self._max_tokens_param = "max_completion_tokens"
                learned_something = True
            if (
                "reasoning_effort" in message
                and "reasoning_effort" not in self._learned_extra_kwargs
            ):
                self._learned_extra_kwargs["reasoning_effort"] = "none"
                learned_something = True
            if "parallel_tool_calls" in message and kwargs.pop("parallel_tool_calls", None) is not None:
                self._accepts_parallel_tool_calls_param = False
                learned_something = True
            if not learned_something:
                raise
            return await _attempt()

    async def _call_tool(
        self, *, system: str, user: str, schema: dict[str, Any], tool_name: str
    ) -> dict[str, Any]:
        client = self._get_client()
        # With parallel tool calling on, a model can answer the forced
        # submit_decision call with tool_id "multi_tool_use.parallel"
        # (OpenAI's internal wrapper for running several tools at once), and
        # the DBA gets "I don't have a tool available for that action".
        extra: dict[str, Any] = (
            {"parallel_tool_calls": False} if self._accepts_parallel_tool_calls_param else {}
        )
        response = await self._create_completion(
            client,
            max_tokens=1024,
            model=self.model,
            **extra,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": tool_name,
                        "description": "Submit your answer.",
                        "parameters": schema,
                    },
                }
            ],
            tool_choice={"type": "function", "function": {"name": tool_name}},
        )
        call = response.choices[0].message.tool_calls[0]
        return json.loads(call.function.arguments)

    async def _call_text(self, *, system: str, user: str) -> str:
        client = self._get_client()
        response = await self._create_completion(
            client,
            max_tokens=512,
            model=self.model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        )
        return response.choices[0].message.content or ""

    async def list_models(self) -> list[str]:
        try:
            client = self._get_client()
            result = await client.models.list()
            ids = [m.id for m in result.data]
            # Filter to chat-capable families where we can tell.
            chat = [
                i
                for i in ids
                if i.startswith(("gpt-", "o1", "o3", "o4", "chatgpt", "deepseek"))
            ]
            return sorted(chat or ids)
        except Exception:  # noqa: BLE001
            return list(self._known_models)


class DeepSeekLLMProvider(OpenAILLMProvider):
    provider_name = "deepseek"
    _default_model = _DEEPSEEK_DEFAULT_MODEL
    _base_url = "https://api.deepseek.com"
    _known_models = _DEEPSEEK_KNOWN
