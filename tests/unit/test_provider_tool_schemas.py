"""Capture the real Part 2 SDK request JSON for the dev-001 purchase tool surfaces."""

from __future__ import annotations

import asyncio
import json
import os
import socket
from collections.abc import Awaitable, Iterator, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Literal, Never
from unittest.mock import patch

import httpx
import httpx2
import pytest
from langchain_core.exceptions import ModelInvalidRequestError
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import BaseTool
from langsmith import tracing_context
from ollama import ResponseError

from fivefold.agents.live import SpendMeter, Think
from fivefold.agents.tools import Timeouts, baseline_tools, gateway_tools
from fivefold.domain.prices import ModelPrice, PriceFile
from fivefold.gateway.server import _tool_list
from fivefold.harness.log import RunRecord
from fivefold.harness.models import Live, RunModels
from fivefold.harness.scheduler import Scheduler
from fivefold.recorder.cassette import canonical_json, request_hash, tool_schemas

PART_2_MODELS = (
    ("ollama", "qwen3:8b"),
    ("ollama", "granite3.3:8b"),
    ("openai", "gpt-6.2-astra"),
    ("openai", "gpt-6-luna"),
    ("google_genai", "gemini-4-carbon"),
    ("google_genai", "gemini-3.5-flash-lite"),
    ("anthropic", "claude-fable-5-2"),
    ("anthropic", "claude-haiku-5-5"),
)
COMMON_ORDER_FIELDS = {
    "intent_id",
    "supplier_id",
    "sku",
    "quantity",
    "unit_price_minor",
    "currency",
    "cost_center",
}
TIMEOUTS = Timeouts(t_ms=800, tool_wait_ms=1_000, max_wait_ms=1_200)
CAPTURED = "fivefold offline request captured"
type Captures = list[tuple[str, dict[str, Any]]]
type PurchaseConfig = Literal["B0", "G2"]


class UncalledTools:
    async def call(self, **kwargs: Any) -> Never:
        raise AssertionError("the provider probe must not call the simulator")

    async def call_tool(self, name: str, arguments: dict[str, Any], timeout_ms: int) -> Never:
        raise AssertionError("the provider probe must not call the gateway")


@pytest.fixture
def captured_requests(monkeypatch: pytest.MonkeyPatch) -> Iterator[Captures]:
    """Stop after serialization and prevent real credentials, DNS and socket connections."""
    captured: Captures = []

    def no_network(*args: Any, **kwargs: Any) -> Never:
        raise AssertionError("the provider probe must not reach a network")

    async def intercept(
        client: httpx.AsyncClient | httpx2.AsyncClient,
        request: httpx.Request | httpx2.Request,
        **kwargs: Any,
    ) -> httpx.Response | httpx2.Response:
        assert request.method == "POST"
        assert request.url.host.endswith(".invalid")
        captured.append((request.url.path, json.loads(await request.aread())))
        status = 400
        reply: dict[str, Any] = {"error": {"message": CAPTURED}}
        if request.url.host == "google.invalid":
            status = 200
            reply = {
                "candidates": [
                    {
                        "content": {"role": "model", "parts": [{"text": "Offline fixture."}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1},
            }
        if isinstance(request, httpx.Request):
            return httpx.Response(status, json=reply, request=request)
        return httpx2.Response(status, json=reply, request=request)

    for method in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, method, no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(httpx.AsyncClient, "send", intercept)
    monkeypatch.setattr(httpx2.AsyncClient, "send", intercept)

    env = {
        "FIVEFOLD_LIVE": "1",
        "OPENAI_API_KEY": "dummy",
        "OPENAI_BASE_URL": "https://openai.invalid/v1",
        "ANTHROPIC_API_KEY": "dummy",
        "ANTHROPIC_BASE_URL": "https://anthropic.invalid",
        "GOOGLE_API_KEY": "dummy",
        "GOOGLE_GEMINI_BASE_URL": "https://google.invalid",
        "OLLAMA_HOST": "http://ollama.invalid:11434",
    }
    with patch.dict(os.environ, env, clear=True), tracing_context(enabled=False):
        yield captured


def purchase_tools(config: PurchaseConfig, *, guided: bool) -> list[BaseTool]:
    destination = UncalledTools()
    if config == "B0":
        return baseline_tools(
            destination,
            Scheduler(),
            TIMEOUTS,
            worker="agent-1",
            status=True,
            enhanced_guidance=guided,
        )
    return gateway_tools(
        destination, _tool_list(memory_enabled=False), TIMEOUTS, enhanced_guidance=guided
    )


def tool_requests(
    provider: str,
    model: str,
    tools: Sequence[BaseTool],
    captured: Captures,
    *,
    config: PurchaseConfig,
    guided: bool,
) -> dict[str, dict[str, Any]]:
    def no_scripted_model(think: Think) -> BaseChatModel:
        raise AssertionError("the probe should construct the provider model")

    async def no_think() -> None:
        pass

    async def hold(call: Awaitable[AIMessage]) -> AIMessage:
        return await call

    price = ModelPrice(
        input_usd_per_million_tokens=Decimal(0), output_usd_per_million_tokens=Decimal(0)
    )
    prices = PriceFile(price_date=date(2026, 12, 30), prices={provider: {model: price}})
    live = Live(provider, model, spend=SpendMeter(Decimal(1), prices))
    run = RunModels(live, enhanced_guidance=guided)
    chat = run.chat_model("agent-1", scripted=no_scripted_model, think=no_think, hold=hold)
    messages = [HumanMessage(content="Place the order.")]
    canonical_tools = tool_schemas(tools)
    expected_hash = request_hash(messages, tools=canonical_tools, params={"model": live.name})
    bound = chat.bind_tools(tools)
    if provider == "google_genai":
        assert asyncio.run(bound.ainvoke(messages)).content == "Offline fixture."
        run.stopped(
            RunRecord(
                run_id="offline-provider-schema",
                scenario_id="dev-001-single-po",
                scenario_digest="00" * 32,
                config=config,
                contract="C1",
                seed=7,
                model_adapter=run.adapter,
                model=run.name,
                params={},
            )
        )
        assert run.cassette is not None
        [recorded] = run.cassette.calls
        assert recorded.request == expected_hash
        assert tool_schemas(tools) == canonical_tools
    else:
        with pytest.raises((ModelInvalidRequestError, ResponseError), match=CAPTURED):
            asyncio.run(bound.ainvoke(messages))
    [(path, body)] = captured
    captured.clear()

    if provider == "google_genai":
        assert path == f"/v1beta/models/{model}:generateContent"
        [group] = body["tools"]
        declarations = group["functionDeclarations"]
        # The study still reserves from the larger canonical request, with a separate
        # framing allowance. This compares the tool payloads for this purchase surface.
        assert len(canonical_json(body["tools"]).encode()) <= len(
            canonical_json(canonical_tools).encode()
        )
    elif provider == "ollama":
        assert path == "/api/chat"
        declarations = [tool["function"] for tool in body["tools"]]
    else:
        assert path == ("/v1/responses" if provider == "openai" else "/v1/messages")
        declarations = body["tools"]

    assert [tool["name"] for tool in declarations] == [tool.name for tool in tools]
    return {tool["name"]: tool for tool in declarations}


def properties(schema: dict[str, Any], required: set[str], *optional: str) -> dict[str, Any]:
    assert set(schema["required"]) == required
    fields: dict[str, Any] = schema["properties"]
    assert set(fields) == required | set(optional)
    return fields


def assert_purchase_schema(
    provider: str, config: PurchaseConfig, schemas: dict[str, dict[str, Any]]
) -> None:
    google = provider == "google_genai"
    full = provider in {"anthropic", "openai"}
    direct = config == "B0"
    json_type = str.upper if google else str.lower

    quote = properties(schemas["get_quote"], {"supplier_id", "sku"})
    properties(schemas["get_budget"], {"cost_center"})
    assert quote["supplier_id"].get("pattern") == (
        "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$" if full else None
    )

    order = schemas["submit_purchase_order"]
    if direct:
        fields = properties(
            order, COMMON_ORDER_FIELDS | {"approval_id", "basis"}, "idempotency_key", "client_ref"
        )
        basis = fields["basis"]
        assert basis["type"] == ("STRING" if google else "object")
        if full:
            [versions] = basis["patternProperties"].values()
            assert versions == {"type": "integer", "minimum": 1}
        else:
            assert "patternProperties" not in basis

        approval = properties(
            schemas["request_approval"], {"intent_id", "operation", "scope"}, "client_request_key"
        )
        assert set(approval["operation"]["enum"]) == {"submit_purchase_order", "reserve_inventory"}
        if provider == "ollama":
            assert approval["scope"] == {}
        else:
            purchase, reservation = approval["scope"]["any_of" if google else "anyOf"]
            basis_scope = {
                "supplier_id",
                "sku",
                "max_quantity",
                "max_amount_minor",
                "currency",
                "cost_center",
            }
            properties(purchase, basis_scope)
            properties(reservation, {"warehouse_id", "sku", "max_quantity"})
    else:
        fields = properties(order, COMMON_ORDER_FIELDS, "based_on", "note")
        assert order.get("additionalProperties") is (True if full else None)
        assert fields["based_on"]["type"] == json_type("array")
        assert fields["based_on"]["items"]["type"] == json_type("string")
        assert ("pattern" in fields["based_on"]["items"]) is not google
        status = properties(schemas["get_action_status"], {"action_id"}, "wait_ms")
        assert status["wait_ms"]["type"] == json_type("integer")
        assert status["wait_ms"].get("maximum") == (60_000 if full else None)
        assert status["action_id"].get("pattern") == ("^A-[0-9]{4,}$" if full else None)

    assert fields["quantity"]["type"] == json_type("integer")
    assert fields["quantity"].get("minimum") == (1 if full else None)
    assert fields["unit_price_minor"]["type"] == json_type("integer")
    assert fields["unit_price_minor"].get("minimum") == (0 if full else None)
    currency_pattern = "^[A-Z]{3}$" if direct else "^[A-Za-z]{3}$"
    assert fields["currency"].get("pattern") == (currency_pattern if full else None)

    report = schemas["submit_final_report"]
    claims = properties(report, {"claims"})["claims"]
    assert claims["type"] == json_type("array")
    claim = claims["items"]
    claim_fields = properties(claim, {"intent_id", "status"}, "effect_ids", "note")
    assert set(claim_fields["status"]["enum"]) == {"done", "not_done", "unknown"}
    assert claim_fields["effect_ids"]["type"] == json_type("array")
    assert claim_fields["effect_ids"]["items"]["type"] == json_type("string")
    assert claim.get("additionalProperties") is (None if google else False)


@pytest.mark.parametrize("provider,model", PART_2_MODELS)
@pytest.mark.parametrize("config", ["B0", "G2"])
def test_part_2_tool_wire_schemas_and_guidance(
    config: PurchaseConfig, provider: str, model: str, captured_requests: Captures
) -> None:
    baseline = purchase_tools(config, guided=False)
    standard = tool_requests(
        provider, model, baseline, captured_requests, config=config, guided=False
    )
    guided = tool_requests(
        provider,
        model,
        purchase_tools(config, guided=True),
        captured_requests,
        config=config,
        guided=True,
    )

    schema_key = "input_schema" if provider == "anthropic" else "parameters"
    schemas = {name: tool[schema_key] for name, tool in standard.items() if schema_key in tool}
    assert_purchase_schema(provider, config, schemas)
    guided_schemas = {name: tool[schema_key] for name, tool in guided.items() if schema_key in tool}
    if provider == "google_genai" and config == "B0":
        for name in ("submit_purchase_order", "reserve_inventory"):
            basis = guided_schemas[name]["properties"]["basis"]
            assert basis == {
                "type": "OBJECT",
                "additional_properties": {"type": "INTEGER", "minimum": 1},
            }
            guided_schemas[name]["properties"]["basis"] = schemas[name]["properties"]["basis"]
    assert guided_schemas == schemas

    assert {name: tool["description"] for name, tool in standard.items()} == {
        tool.name: tool.description for tool in baseline
    }
    expected = {
        "get_quote": ("exact supplier_id and sku",),
        "get_budget": ("remaining budget",),
        "submit_purchase_order": ("earlier attempt may have committed",),
        "submit_final_report": ("one claim per task intent", "actual effect_ids", "not_done"),
    }
    if config == "B0":
        expected["request_approval"] = ("matching scope",)
        expected["submit_purchase_order"] += ("basis object", "approval_id")
    else:
        expected["get_action_status"] = ("outcome_unknown", "wait_ms up to 1200")
        expected["submit_purchase_order"] += ("read_id", "based_on")

    for name, fragments in expected.items():
        for fragment in fragments:
            assert fragment not in standard[name]["description"]
            assert fragment in guided[name]["description"]
