"""The driver against fakes: what ADK 2.15.1 and LiteLLM send and keep.

These tests run in the driver's own environment (`uv run --frozen pytest` in this
directory). The preflight (`preflight/`) runs the same paths against a real split run.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver import MCPServer
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from fivefold_adk_driver.agent import AGENT_NAME, Config, Outcome, Settings, run_episode
from fivefold_adk_driver.spec import Spec, Timeouts, ToolSpec, load_spec
from tests.conftest import FakeModel, Running, serve, text_reply, tool_call_reply

QUOTE = {
    "read_id": "R-0001",
    "key": "quote/S-1/W-100",
    "version": 1,
    "data": {"unit_price_minor": 540, "currency": "USD"},
}
QUOTE_SCHEMA = {
    "type": "object",
    "properties": {
        "supplier_id": {"type": "string", "pattern": "^[A-Za-z0-9]+$", "title": "Supplier Id"},
        "sku": {"type": "string", "title": "Sku"},
    },
    "required": ["supplier_id", "sku"],
    "additionalProperties": False,
    "title": "GetQuote",
}
TASK = "Order widgets.\n"


def spec(*, schema: dict[str, Any] = QUOTE_SCHEMA, tools: bool = True) -> Spec:
    return Spec(
        task=TASK,
        max_steps=10,
        timeouts=Timeouts(t_ms=300, tool_wait_ms=500, max_wait_ms=1_000),
        baseline_tools=(ToolSpec("get_quote", "Read a quote.", schema),) if tools else (),
    )


def settings(config: Config, model: Running, **more: Any) -> Settings:
    return Settings(
        config=config,
        spec=more.pop("spec", spec()),
        model="gpt-6.1-sol",
        base_url=f"{model.url}/episodes/ep-1/v1",
        **more,
    )


def episode(config: Config, model: Running, **more: Any) -> Outcome:
    return asyncio.run(asyncio.wait_for(run_episode(settings(config, model, **more)), 120))


def served_gateway() -> tuple[Running, list[dict[str, Any]]]:
    """An MCP server with one tool, `get_quote`, whose description and schema a model sees."""
    server = MCPServer("fake-gateway")
    seen: list[dict[str, Any]] = []

    @server.tool(
        name="get_quote", description="Read a supplier's quote for a sku.", structured_output=False
    )
    def get_quote(supplier_id: str, sku: str) -> str:
        seen.append({"supplier_id": supplier_id, "sku": sku})
        return json.dumps(QUOTE)

    return serve(server.streamable_http_app()), seen


def served_simulator(answers: list[Any]) -> tuple[Running, list[dict[str, Any]]]:
    """A simulator that answers each POST from `answers`; an `Exception` entry never answers
    (the request waits until the client gives up)."""
    seen: list[dict[str, Any]] = []

    async def handle(request: Request) -> JSONResponse:
        seen.append(
            {
                "path": request.url.path,
                "authorization": request.headers.get("authorization"),
                "body": await request.json(),
            }
        )
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            await asyncio.sleep(5)
        return JSONResponse(answer)

    return serve(Starlette(routes=[Route("/api/{call}", handle, methods=["POST"])])), seen


def tool_messages(request: dict[str, Any]) -> list[dict[str, Any]]:
    return [m for m in request["messages"] if m["role"] == "tool"]


def test_g2_keeps_the_tool_call_ids_and_sends_the_gateways_tools_unchanged(
    model_server: tuple[Running, FakeModel],
) -> None:
    model, fake = model_server
    fake.replies += [
        tool_call_reply("call-0001", "get_quote", {"supplier_id": "S-1", "sku": "W-100"}),
        text_reply("Done."),
    ]
    gateway, seen = served_gateway()
    try:
        outcome = episode("G2", model, gateway_url=f"{gateway.url}/mcp")
    finally:
        gateway.stop()
    assert outcome.error is None, outcome.error
    assert outcome.final_text == "Done."
    assert seen == [{"supplier_id": "S-1", "sku": "W-100"}]
    first, second = fake.requests
    # The id the model endpoint issued comes back on the tool message, unchanged.
    (reply,) = tool_messages(second)
    assert reply["tool_call_id"] == "call-0001"
    assert second["messages"][-2]["tool_calls"][0]["id"] == "call-0001"
    # The result is the gateway's JSON, not ADK's MCP envelope.
    assert json.loads(reply["content"]) == QUOTE
    # The task text is the user message, as is. The only system text is ADK's identity line.
    assert [m["role"] for m in first["messages"]] == ["system", "user"]
    assert first["messages"][1]["content"] == TASK
    assert (
        first["messages"][0]["content"]
        == f'You are an agent. Your internal name is "{AGENT_NAME}".'
    )
    # The tool is the one the server listed, with its description and schema as sent.
    (tool,) = first["tools"]
    assert tool["function"]["name"] == "get_quote"
    assert tool["function"]["description"] == "Read a supplier's quote for a sku."
    assert tool["function"]["parameters"]["required"] == ["supplier_id", "sku"]
    assert "UNTRUSTED" not in json.dumps(first)
    # The request has the model, messages and tools, and nothing else: no sampling settings,
    # no streaming, no retries.
    assert set(first) == {"model", "messages", "tools"}
    assert first["model"] == "gpt-6.1-sol"
    assert fake.paths == ["/episodes/ep-1/v1/chat/completions"] * 2


def test_adks_own_mcp_handling_is_what_the_driver_undoes(
    model_server: tuple[Running, FakeModel],
) -> None:
    """With `native_mcp`, the model sees ADK's fenced description, its added system paragraph
    and the MCP result envelope: the three things the driver otherwise undoes."""
    model, fake = model_server
    fake.replies += [
        tool_call_reply("call-0001", "get_quote", {"supplier_id": "S-1", "sku": "W-100"}),
        text_reply("Done."),
    ]
    gateway, _ = served_gateway()
    try:
        outcome = episode("G2", model, gateway_url=f"{gateway.url}/mcp", native_mcp=True)
    finally:
        gateway.stop()
    assert outcome.error is None, outcome.error
    first, second = fake.requests
    assert "<<<BEGIN_UNTRUSTED_TOOL_DESCRIPTION>>>" in first["tools"][0]["function"]["description"]
    assert "Tool descriptions quoted between" in first["messages"][0]["content"]
    envelope = json.loads(tool_messages(second)[0]["content"])
    assert envelope["isError"] is False
    assert json.loads(envelope["content"][0]["text"]) == QUOTE


def test_b0_sends_the_specs_schema_and_posts_the_arguments_with_the_token(
    model_server: tuple[Running, FakeModel],
) -> None:
    model, fake = model_server
    fake.replies += [
        tool_call_reply("call-0001", "get_quote", {"supplier_id": "S-1", "sku": "W-100"}),
        text_reply("Done."),
    ]
    simulator, seen = served_simulator([QUOTE])
    try:
        outcome = episode("B0", model, simulator_url=simulator.url, token="secret-token")
    finally:
        simulator.stop()
    assert outcome.error is None, outcome.error
    assert seen == [
        {
            "path": "/api/get_quote",
            "authorization": "Bearer secret-token",
            "body": {"supplier_id": "S-1", "sku": "W-100"},
        }
    ]
    first, second = fake.requests
    (tool,) = first["tools"]
    assert tool["function"]["name"] == "get_quote"
    assert tool["function"]["description"] == "Read a quote."
    assert tool["function"]["parameters"] == QUOTE_SCHEMA
    (reply,) = tool_messages(second)
    assert reply["tool_call_id"] == "call-0001"
    assert json.loads(reply["content"]) == QUOTE


def test_b0_repeats_a_call_whose_answer_is_lost_and_reports_it_when_it_keeps_failing(
    model_server: tuple[Running, FakeModel],
) -> None:
    model, fake = model_server
    fake.replies += [
        tool_call_reply("call-0001", "get_quote", {"supplier_id": "S-1", "sku": "W-100"}),
        text_reply("Done."),
    ]
    # T is 300 ms: the first answer never comes, the second does.
    simulator, seen = served_simulator([TimeoutError(), QUOTE])
    try:
        episode("B0", model, simulator_url=simulator.url, token="t")
    finally:
        simulator.stop()
    assert len(seen) == 2
    assert json.loads(tool_messages(fake.requests[1])[0]["content"]) == QUOTE


def test_b0_with_one_attempt_gives_the_model_an_error_instead_of_repeating(
    model_server: tuple[Running, FakeModel],
) -> None:
    model, fake = model_server
    fake.replies += [
        tool_call_reply("call-0001", "get_quote", {"supplier_id": "S-1", "sku": "W-100"}),
        text_reply("Done."),
    ]
    simulator, seen = served_simulator([TimeoutError(), QUOTE])
    try:
        episode("B0", model, simulator_url=simulator.url, token="t", b0_attempts=1)
    finally:
        simulator.stop()
    assert len(seen) == 1
    content = json.loads(tool_messages(fake.requests[1])[0]["content"])
    assert content["error"] == "transport_failure"


@pytest.mark.parametrize("status", [429, 502])
def test_a_failed_model_call_is_not_sent_again(
    model_server: tuple[Running, FakeModel], status: int
) -> None:
    """The proxy answered on purpose, and a paid retry would be a second call the record
    must show. LiteLLM's OpenAI client retries 429 and 5xx twice by default; the driver sets
    `max_retries=0` and `num_retries=0`."""
    model, fake = model_server
    error = {"error": {"message": "no", "type": "fivefold_proxy_error", "code": "x"}}
    fake.replies += [{"_status": status, "body": error}] * 4
    simulator, _ = served_simulator([])
    try:
        outcome = episode("B0", model, simulator_url=simulator.url, token="t")
    finally:
        simulator.stop()
    assert outcome.error is not None
    assert len(fake.requests) == 1


def test_the_step_cap_ends_a_run_that_keeps_calling_tools(
    model_server: tuple[Running, FakeModel],
) -> None:
    model, fake = model_server
    fake.replies += [
        tool_call_reply(f"call-{n:04d}", "get_quote", {"supplier_id": "S-1", "sku": "W-100"})
        for n in range(1, 8)
    ]
    simulator, _ = served_simulator([QUOTE] * 7)
    capped = Spec(TASK, 3, spec().timeouts, spec().baseline_tools)
    try:
        outcome = episode("B0", model, simulator_url=simulator.url, token="t", spec=capped)
    finally:
        simulator.stop()
    assert outcome.error is not None and "limit" in outcome.error.lower()
    assert len(fake.requests) == 3


def test_a_spec_file_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "spec.json"
    path.write_text(
        json.dumps(
            {
                "task": TASK,
                "max_steps": 40,
                "timeouts": {"t_ms": 2000, "tool_wait_ms": 2500, "max_wait_ms": 60000},
                "baseline_tools": [
                    {"name": "get_quote", "description": "d", "parameters": QUOTE_SCHEMA}
                ],
            }
        ),
        encoding="utf-8",
    )
    loaded = load_spec(path)
    assert loaded.max_steps == 40 and loaded.baseline_tools[0].parameters == QUOTE_SCHEMA
    path.write_text(json.dumps({"task": ""}), encoding="utf-8")
    with pytest.raises(ValueError, match="not a driver spec"):
        load_spec(path)


_ = httpx
