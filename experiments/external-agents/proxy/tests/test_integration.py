"""The proxy as a separate process, driven by the `openai` Python client.

Checked in openai 3.51.0 (`.venv/lib/python3.12/site-packages/openai`): `OpenAI(api_key=,
base_url=, max_retries=)`; `client.chat.completions.create(model=, messages=, tools=)`
returns a `ChatCompletion` with `choices[0].message.tool_calls[i].function.name/arguments`;
`client.responses.create(model=, input=)` returns a `Response` with `output` items and
`output_text`.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from openai import OpenAI

from tests.conftest import GATEWAY_SEQUENCE, SCENARIO_PATH, tool_result


@pytest.fixture
def proxy_url(tmp_path: Path) -> Iterator[str]:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen(
        [
            sys.executable, "-m", "metering_proxy", "--run-id", "it", "--record-dir", str(tmp_path),
            "--port", str(port), "--backend", "scripted", "--scenario", str(SCENARIO_PATH),
            "--configuration", "G2",
        ],
    )  # fmt: skip
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                if httpx.get(f"{url}/healthz").status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        else:
            raise AssertionError("the proxy did not start")
        yield url
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_the_openai_client_gets_the_scripted_tool_calls_from_chat_completions(
    proxy_url: str,
) -> None:
    client = OpenAI(api_key="dummy", base_url=f"{proxy_url}/episodes/ep-1/v1", max_retries=0)
    messages: list[Any] = [{"role": "user", "content": "task"}]
    names: list[str] = []
    reads: list[int] = []
    while True:
        completion = client.chat.completions.create(model="any", messages=messages)
        message = completion.choices[0].message
        if not message.tool_calls:
            assert message.content == "Done."
            break
        call = message.tool_calls[0]
        assert call.type == "function"
        names.append(call.function.name)
        result = tool_result(call.function.name, json.loads(call.function.arguments), reads)
        messages += [
            {"role": "assistant", "content": None, "tool_calls": [call.model_dump()]},
            {"role": "tool", "tool_call_id": call.id, "content": json.dumps(result)},
        ]
    assert names == GATEWAY_SEQUENCE


def test_the_openai_client_gets_the_scripted_tool_calls_from_responses(proxy_url: str) -> None:
    client = OpenAI(api_key="dummy", base_url=f"{proxy_url}/v1", max_retries=0)
    items: list[Any] = [{"role": "user", "content": "task"}]
    names: list[str] = []
    reads: list[int] = []
    while True:
        response = client.responses.create(model="any", input=items)
        calls = [item for item in response.output if item.type == "function_call"]
        if not calls:
            assert response.output_text == "Done."
            break
        call = calls[0]
        names.append(call.name)
        result = tool_result(call.name, json.loads(call.arguments), reads)
        items += [
            call.model_dump(exclude_none=True),
            {"type": "function_call_output", "call_id": call.call_id, "output": json.dumps(result)},
        ]
    assert names == GATEWAY_SEQUENCE
    status = httpx.get(f"{proxy_url}/status").json()
    assert status["backend"] == "scripted"
    assert status["calls"] == len(GATEWAY_SEQUENCE) + 1
