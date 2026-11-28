"""The scripted backend's tool-call sequence, over both APIs, and its refusals."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from fivefold.agents.policy import Mode
from fivefold.domain.scenario import Scenario
from metering_proxy.digest import digest_json
from metering_proxy.scripted_backend import ScriptedBackend
from tests.conftest import (
    GATEWAY_SEQUENCE,
    play_chat,
    play_responses,
    read_record,
    scripted_app,
)


def test_chat_completions_replays_the_policy_then_ends_with_a_message(
    scenario: Scenario, tmp_path: Path
) -> None:
    with TestClient(scripted_app(scenario, tmp_path)) as client:
        assert play_chat(client.post) == GATEWAY_SEQUENCE


def test_the_responses_api_gets_the_same_sequence(scenario: Scenario, tmp_path: Path) -> None:
    with TestClient(scripted_app(scenario, tmp_path)) as client:
        assert play_responses(client.post) == GATEWAY_SEQUENCE


def test_calls_have_the_in_process_ids_and_the_policys_arguments(
    scenario: Scenario, tmp_path: Path
) -> None:
    with TestClient(scripted_app(scenario, tmp_path)) as client:
        first = client.post("/v1/chat/completions", json={"model": "m", "messages": []}).json()
    call = first["choices"][0]["message"]["tool_calls"][0]
    assert call["id"] == "call-0001"
    assert call["function"]["name"] == "get_quote"
    assert json.loads(call["function"]["arguments"]) == {"supplier_id": "S-1", "sku": "W-100"}
    assert first["choices"][0]["finish_reason"] == "tool_calls"


def test_answers_are_deterministic(scenario: Scenario, tmp_path: Path) -> None:
    body = {"model": "m", "input": "do the task"}
    with TestClient(scripted_app(scenario, tmp_path)) as client:
        assert (
            client.post("/v1/responses", json=body).json()
            == client.post("/v1/responses", json=body).json()
        )


def test_b0_starts_where_g_does_but_is_a_separate_policy(
    scenario: Scenario, tmp_path: Path
) -> None:
    backend = ScriptedBackend(scenario, Mode.BASELINE)
    assert backend.next_call([]).name == "get_quote"  # type: ignore[union-attr]


def test_a_result_for_another_call_id_is_refused_and_recorded(
    scenario: Scenario, tmp_path: Path
) -> None:
    messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-0099",
                    "type": "function",
                    "function": {"name": "get_quote", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call-0099", "content": "{}"},
    ]
    with TestClient(scripted_app(scenario, tmp_path)) as client:
        reply = client.post("/v1/chat/completions", json={"model": "m", "messages": messages})
    assert reply.status_code == 422
    assert reply.json()["error"]["code"] == "fivefold_script_mismatch"
    call = read_record(tmp_path, "scripted-run")[1]
    assert call["outcome"] == "refused"
    assert call["refusal"] == "fivefold_script_mismatch"


def test_a_result_from_another_tool_is_refused(scenario: Scenario, tmp_path: Path) -> None:
    messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-0001",
                    "type": "function",
                    "function": {"name": "get_inventory", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call-0001", "content": "{}"},
    ]
    with TestClient(scripted_app(scenario, tmp_path)) as client:
        reply = client.post("/v1/chat/completions", json={"model": "m", "messages": messages})
    assert reply.status_code == 422
    assert "not get_quote" in reply.json()["error"]["message"]


def test_responses_state_held_by_the_server_is_refused(scenario: Scenario, tmp_path: Path) -> None:
    with TestClient(scripted_app(scenario, tmp_path)) as client:
        reply = client.post(
            "/v1/responses", json={"model": "m", "input": [], "previous_response_id": "resp_1"}
        )
    assert reply.status_code == 400
    assert reply.json()["error"]["code"] == "unsupported_state"


def test_tool_result_content_may_be_a_list_of_text_parts(
    scenario: Scenario, tmp_path: Path
) -> None:
    quote = {
        "read_id": "R-1",
        "key": "quote/S-1/W-100",
        "version": 1,
        "data": {
            "unit_price_minor": 540,
            "currency": "USD",
            "min_quantity": 10,
            "status": "active",
        },
    }
    messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-0001",
                    "type": "function",
                    "function": {"name": "get_quote", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call-0001",
            "content": [{"type": "text", "text": json.dumps(quote)}],
        },
    ]
    with TestClient(scripted_app(scenario, tmp_path)) as client:
        reply = client.post("/v1/chat/completions", json={"model": "m", "messages": messages})
    call = reply.json()["choices"][0]["message"]["tool_calls"][0]
    assert call["id"] == "call-0002"
    assert json.loads(call["function"]["arguments"]) == {"supplier_id": "S-2", "sku": "W-100"}


def test_the_record_holds_digests_and_zero_usage(scenario: Scenario, tmp_path: Path) -> None:
    body = {"model": "m", "messages": [{"role": "user", "content": "go"}]}
    with TestClient(scripted_app(scenario, tmp_path)) as client:
        reply = client.post("/v1/chat/completions", json=body, headers={"X-Fivefold-Episode": "e1"})
    header, call = read_record(tmp_path, "scripted-run")
    assert header["type"] == "run"
    assert header["backend"]["kind"] == "scripted"
    assert header["backend"]["mode"] == "gateway"
    assert len(header["backend"]["scenario_sha256"]) == 64
    assert call["seq"] == 1
    assert call["episode"] == "e1"
    assert call["request_sha256"] == digest_json(body)
    assert call["response_sha256"] == digest_json(reply.json())
    assert call["usage"] == {"input_tokens": 0, "output_tokens": 0}
    assert call["cost_usd"] == "0"
    assert call["wall_ms"] >= 0
