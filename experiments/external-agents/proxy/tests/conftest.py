"""Shared fixtures: the dev scenario, a price file and budget, a fake upstream, and a
conversation driver that plays tool results back to the proxy."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from fivefold.agents.policy import Mode
from fivefold.domain.scenario import Scenario, load_scenario_file
from metering_proxy.app import ProxyConfig, ScriptedConfig, Upstream, create_app
from metering_proxy.budget import Budget, load_budget
from metering_proxy.scripted_backend import ScriptedBackend

ROOT = Path(__file__).resolve().parents[4]
SCENARIO_PATH = ROOT / "scenarios" / "dev" / "dev-001-single-po.yaml"
GATEWAY_SEQUENCE = [
    "get_quote",
    "get_quote",
    "get_budget",
    "submit_purchase_order",
    "get_action_status",
    "submit_final_report",
]

PRICES = """\
price_date: 2026-12-01
prices:
  openai:
    "gpt-test":
      input_usd_per_million_tokens: 2
      output_usd_per_million_tokens: 10
    "free-model":
      input_usd_per_million_tokens: 0
      output_usd_per_million_tokens: 0
"""


@pytest.fixture
def scenario() -> Scenario:
    return load_scenario_file(SCENARIO_PATH)


def write_budget(
    directory: Path,
    *,
    episode: str = "0.50",
    run: str = "30",
    max_output: int = 1000,
    amendment: str = "record: '0027'\n  date: 2026-12-01",
) -> Path:
    (directory / "prices.yaml").write_text(PRICES)
    path = directory / "budget.yaml"
    path.write_text(
        f"amendment:\n  {amendment}\nprices: prices.yaml\nepisode_cap_usd: {episode}\n"
        f"run_cap_usd: {run}\nmax_output_tokens: {max_output}\n"
    )
    return path


@pytest.fixture
def budget(tmp_path: Path) -> Budget:
    return load_budget(write_budget(tmp_path))


def tool_result(name: str, args: dict[str, Any], reads: list[int]) -> dict[str, Any]:
    """The gateway's answer to a scripted call, enough for the policy to finish."""
    if name in ("get_quote", "get_budget"):
        reads.append(1)
        if name == "get_quote":
            supplier = str(args["supplier_id"])
            key = f"quote/{supplier}/W-100"
            price = {"S-1": 540, "S-2": 575}[supplier]
            data: dict[str, Any] = {
                "unit_price_minor": price,
                "currency": "USD",
                "min_quantity": 10,
                "lead_time_days": 5,
                "status": "active",
            }
        else:
            key = "budget/CC-OPS"
            data = {"limit_minor": 100_000, "committed_minor": 0}
        return {"read_id": f"R-{len(reads):04d}", "key": key, "version": 1, "data": data}
    if name in ("submit_purchase_order", "get_action_status"):
        return {
            "result": "action",
            "action_id": "A-0001",
            "intent_id": "REQ-1",
            "state": "confirmed",
            "effect_id": "PO-0001",
            "reason": "committed",
            "stale": [],
        }
    return {"result": "accepted"}


Post = Callable[..., Any]


def play_chat(post: Post, prefix: str = "") -> list[str]:
    """Play a whole Chat Completions conversation through `post`; return the tool names."""
    messages: list[dict[str, Any]] = [{"role": "user", "content": "task"}]
    names: list[str] = []
    reads: list[int] = []
    while True:
        reply = post(f"{prefix}/v1/chat/completions", json={"model": "m", "messages": messages})
        assert reply.status_code == 200, reply.text
        message = reply.json()["choices"][0]["message"]
        if not message.get("tool_calls"):
            assert message["content"] == "Done."
            return names
        call = message["tool_calls"][0]
        name = call["function"]["name"]
        names.append(name)
        result = tool_result(name, json.loads(call["function"]["arguments"]), reads)
        messages += [
            message,
            {"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result)},
        ]


def play_responses(post: Post, prefix: str = "") -> list[str]:
    """The same conversation through the Responses API, with the whole input each time."""
    items: list[dict[str, Any]] = [{"role": "user", "content": "task"}]
    names: list[str] = []
    reads: list[int] = []
    while True:
        reply = post(f"{prefix}/v1/responses", json={"model": "m", "input": items})
        assert reply.status_code == 200, reply.text
        output = reply.json()["output"]
        calls = [item for item in output if item["type"] == "function_call"]
        if not calls:
            assert output[0]["content"][0]["text"] == "Done."
            return names
        call = calls[0]
        names.append(call["name"])
        result = tool_result(call["name"], json.loads(call["arguments"]), reads)
        items += [
            call,
            {
                "type": "function_call_output",
                "call_id": call["call_id"],
                "output": json.dumps(result),
            },
        ]


def scripted_app(scenario: Scenario, tmp_path: Path, mode: Mode = Mode.GATEWAY) -> FastAPI:
    backend = ScriptedConfig(ScriptedBackend(scenario, mode), str(SCENARIO_PATH), "G2")
    return create_app(ProxyConfig("scripted-run", tmp_path / "records", backend))


class FakeUpstream:
    """A stand-in for a provider: answers from a queue, counts calls, keeps what it saw."""

    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        self.paths: list[str] = []
        self.replies: list[tuple[int, Any]] = []
        self.delay = False
        self.app = FastAPI()

        @self.app.post("/v1/{rest:path}")
        async def handle(rest: str, request: Request) -> JSONResponse:
            body = await request.json()
            self.seen.append(body)
            self.headers.append(dict(request.headers))
            self.paths.append(rest)
            if self.delay:
                import asyncio

                await asyncio.sleep(0.05)
            status, payload = self.replies.pop(0) if self.replies else (200, ok_answer())
            return JSONResponse(payload, status_code=status)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app))


def ok_answer(tokens_in: int = 1000, tokens_out: int = 500) -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}
        ],
        "usage": {
            "prompt_tokens": tokens_in,
            "completion_tokens": tokens_out,
            "total_tokens": tokens_in + tokens_out,
        },
    }


def provider_app(
    tmp_path: Path, upstream: FakeUpstream, budget: Budget | None, kind: str = "provider"
) -> FastAPI:
    backend = Upstream(kind, "http://upstream/v1", "sk-proxy-key")  # type: ignore[arg-type]
    return create_app(
        ProxyConfig("run-1", tmp_path / "records", backend, budget), upstream.client()
    )


def read_record(tmp_path: Path, run_id: str = "run-1") -> list[dict[str, Any]]:
    path = tmp_path / "records" / f"{run_id}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]
