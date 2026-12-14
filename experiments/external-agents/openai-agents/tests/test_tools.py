"""B0's function tools, with no network: a mock transport stands in for the simulator.

Checked in openai-agents 0.26.0: `FunctionTool.on_invoke_tool(context, input_json)` and
`default_tool_error_function(context, error)` (`agents/tool.py`); and in httpx2 (the HTTP
client the SDK's MCP stack and the openai client use): `AsyncClient(transport=, base_url=)`
and `MockTransport` (`httpx2/_transports/mock.py`).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, cast

import httpx2
import pytest
from agents import FunctionTool
from agents.mcp import MCPServerStreamableHttp
from agents.tracing import get_trace_provider

from fivefold.agents.tools import BASELINE_TOOLS, STATUS_TOOLS
from fivefold.domain.api import GetQuote
from openai_agents_driver.driver import (
    Timeouts,
    baseline_function_tools,
    disable_tracing,
    gateway_server,
    model_client,
)

TIMEOUTS = Timeouts(t_ms=800, max_wait_ms=60_000)
ERROR = "An error occurred while running the tool."


def tools(
    handler: Any, *, status: bool = False, t_ms: int = 800
) -> tuple[dict[str, FunctionTool], list[httpx2.Request]]:
    seen: list[httpx2.Request] = []

    async def record(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return cast(httpx2.Response, await handler(request))

    client = httpx2.AsyncClient(
        transport=httpx2.MockTransport(record), base_url="http://simulator.test"
    )
    built = baseline_function_tools(
        client, "token-1", Timeouts(t_ms, TIMEOUTS.max_wait_ms), status=status
    )
    return {tool.name: tool for tool in built}, seen


async def ok(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, json={"answer": "fact", "version": 1})


async def call(tool: FunctionTool, arguments: dict[str, Any]) -> str:
    return cast(str, await tool.on_invoke_tool(cast(Any, None), json.dumps(arguments)))


def test_the_tools_are_the_in_process_agents_with_its_names_and_descriptions() -> None:
    named, _ = tools(ok, status=True)
    specs = BASELINE_TOOLS + STATUS_TOOLS
    assert list(named) == [spec.name for spec in specs]
    for spec in specs:
        assert named[spec.name].description == spec.description
        assert named[spec.name].params_json_schema == spec.model.model_json_schema()
        assert named[spec.name].strict_json_schema is False
    assert [t for t in tools(ok)[0]] == [spec.name for spec in BASELINE_TOOLS]


def test_a_call_posts_the_validated_body_with_the_agents_token_and_returns_sorted_json() -> None:
    named, seen = tools(ok)
    text = asyncio.run(call(named["get_quote"], {"supplier_id": "S-1", "sku": "W-100"}))
    assert text == '{"answer": "fact", "version": 1}'
    (request,) = seen
    assert request.url.path == "/api/get_quote"
    assert request.headers["authorization"] == "Bearer token-1"
    assert json.loads(request.content) == GetQuote(supplier_id="S-1", sku="W-100").model_dump(
        mode="json"
    )


def test_a_wait_over_the_runs_limit_is_refused_before_anything_is_sent() -> None:
    named, seen = tools(ok)
    text = asyncio.run(
        call(named["get_approval_status"], {"approval_id": "APR-0001", "wait_ms": 60_001})
    )
    assert text == ERROR
    assert seen == []


def test_an_invalid_argument_is_refused_before_anything_is_sent() -> None:
    named, seen = tools(ok)
    assert asyncio.run(call(named["get_quote"], {"supplier_id": "S 1", "sku": "W-100"})) == ERROR
    assert seen == []


def test_a_server_error_is_not_retried_and_gets_the_sdks_error_text() -> None:
    async def failing(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503)

    named, seen = tools(failing)
    assert asyncio.run(call(named["get_quote"], {"supplier_id": "S-1", "sku": "W-100"})) == ERROR
    assert len(seen) == 1


def test_a_call_with_no_answer_within_t_gets_the_sdks_error_text_and_is_sent_once() -> None:
    async def silent(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(5)
        return httpx2.Response(200, json={})

    named, seen = tools(silent, t_ms=50)
    assert asyncio.run(call(named["get_quote"], {"supplier_id": "S-1", "sku": "W-100"})) == ERROR
    assert len(seen) == 1


def test_the_gateway_client_reads_for_the_longest_wait_and_never_retries() -> None:
    server = gateway_server("http://gateway.test/mcp", TIMEOUTS)
    assert isinstance(server, MCPServerStreamableHttp)
    assert server.client_session_timeout_seconds == pytest.approx(60.8)
    assert server.max_retry_attempts == 0


def test_the_model_client_does_not_retry() -> None:
    client = model_client("http://proxy.test/episodes/e/v1")
    assert client.max_retries == 0
    assert str(client.base_url) == "http://proxy.test/episodes/e/v1/"


def test_tracing_is_off() -> None:
    disable_tracing()
    assert get_trace_provider().is_disabled()
