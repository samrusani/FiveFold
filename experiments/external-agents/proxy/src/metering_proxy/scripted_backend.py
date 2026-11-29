"""The scripted backend: FiveFold's scripted policy behind an OpenAI-compatible API.

On each request the backend rebuilds the policy for the run's scenario, configuration and
mode, feeds it the tool results already in the conversation (`replay_calls`, which the
in-process scripted model shares), and answers with the policy's next tool call in the
API's format, or with `DONE_TEXT` once the policy ends. It keeps no state between
requests, so it serves any number of episodes at once. Tool call ids are `call-0001`,
`call-0002`, ... as in the in-process model, so a driver must send them back unchanged.

Answers are deterministic: ids come from the request's digest, `created` is 0, and usage
is 0 tokens (the scripted adapter spends no tokens).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from fivefold.agents.policy import Mode, ToolCall, scripted_policy
from fivefold.agents.scripted import DONE_TEXT, ScriptError, ToolResult, call_id, replay_calls
from fivefold.domain.scenario import Scenario
from metering_proxy.budget import Refusal

CHAT = "chat.completions"
RESPONSES = "responses"


def _text(content: object) -> object:
    """A tool result's content as text: a string, or the text parts of a list joined."""
    if isinstance(content, list):
        parts = [p.get("text") for p in content if isinstance(p, Mapping)]
        texts = [p for p in parts if isinstance(p, str)]
        if texts and len(texts) == len(content):
            return "".join(texts)
        return json.dumps(content)
    return content


def chat_results(body: Mapping[str, Any]) -> list[ToolResult]:
    """The tool results of a Chat Completions request's `messages`, in order. A result's
    tool name comes from the assistant call it answers."""
    messages = body.get("messages")
    if not isinstance(messages, list):
        raise Refusal(400, "invalid_request", "messages must be a list")
    names: dict[str, str] = {}
    results: list[ToolResult] = []
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        for call in message.get("tool_calls") or []:
            if isinstance(call, Mapping) and isinstance(call.get("function"), Mapping):
                names[str(call.get("id"))] = str(call["function"].get("name"))
        if message.get("role") == "tool":
            ident = str(message.get("tool_call_id"))
            results.append(ToolResult(ident, names.get(ident), _text(message.get("content"))))
    return results


def responses_results(body: Mapping[str, Any]) -> list[ToolResult]:
    """The tool results of a Responses request's `input` items, in order."""
    if body.get("previous_response_id") is not None or body.get("conversation") is not None:
        raise Refusal(
            400,
            "unsupported_state",
            "the scripted backend is stateless: send the whole conversation as `input`,"
            " not `previous_response_id` or `conversation`",
        )
    items = body.get("input")
    if isinstance(items, str) or items is None:
        return []
    if not isinstance(items, list):
        raise Refusal(400, "invalid_request", "input must be a string or a list")
    names: dict[str, str] = {}
    results: list[ToolResult] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        if item.get("type") == "function_call":
            names[str(item.get("call_id"))] = str(item.get("name"))
        elif item.get("type") == "function_call_output":
            ident = str(item.get("call_id"))
            results.append(ToolResult(ident, names.get(ident), _text(item.get("output"))))
    return results


def _chat_answer(model: str, stem: str, call: ToolCall | None, number: int) -> dict[str, Any]:
    if call is None:
        message: dict[str, Any] = {"role": "assistant", "content": DONE_TEXT}
        finish = "stop"
    else:
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id(number),
                    "type": "function",
                    "function": {"name": call.name, "arguments": json.dumps(dict(call.args))},
                }
            ],
        }
        finish = "tool_calls"
    return {
        "id": f"chatcmpl-fivefold-{stem}",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def _responses_answer(model: str, stem: str, call: ToolCall | None, number: int) -> dict[str, Any]:
    if call is None:
        output: list[dict[str, Any]] = [
            {
                "type": "message",
                "id": f"msg_fivefold_{stem}",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": DONE_TEXT, "annotations": []}],
            }
        ]
    else:
        output = [
            {
                "type": "function_call",
                "id": f"fc_fivefold_{stem}",
                "call_id": call_id(number),
                "name": call.name,
                "arguments": json.dumps(dict(call.args)),
                "status": "completed",
            }
        ]
    return {
        "id": f"resp_fivefold_{stem}",
        "object": "response",
        "created_at": 0,
        "status": "completed",
        "model": model,
        "output": output,
        "parallel_tool_calls": False,
        "tool_choice": "auto",
        "tools": [],
        "usage": {
            "input_tokens": 0,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": 0,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 0,
        },
    }


class ScriptedBackend:
    """Answers requests with the scripted policy's next call."""

    def __init__(self, scenario: Scenario, mode: Mode, rank: int = 0) -> None:
        self.scenario = scenario
        self.mode = mode
        self.rank = rank

    def _policy(self) -> Any:
        scenario = self.scenario
        memory_options = {"memory_enabled": True} if scenario.memory_enabled else {}
        return scripted_policy(
            scenario.intents,
            mode=self.mode,
            rank=self.rank,
            max_wait_ms=scenario.params.max_wait_ms,
            **memory_options,
        )

    def next_call(self, results: Sequence[ToolResult]) -> ToolCall | None:
        try:
            return replay_calls(self._policy(), results)
        except ScriptError as error:
            raise Refusal(422, "fivefold_script_mismatch", str(error)) from None

    def answer(self, api: str, body: Mapping[str, Any], digest: str) -> dict[str, Any]:
        """The answer to one request of `api` (`CHAT` or `RESPONSES`), whose canonical
        digest is `digest`."""
        results = chat_results(body) if api == CHAT else responses_results(body)
        call = self.next_call(results)
        model = body.get("model")
        name = model if isinstance(model, str) and model else "fivefold-scripted"
        build = _chat_answer if api == CHAT else _responses_answer
        return build(name, digest[:16], call, len(results) + 1)
