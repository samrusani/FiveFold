"""Recording, digests, caps and refusals on the forwarding path. No provider is called:
the upstream is a fake application reached through an in-process transport."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from metering_proxy.app import ConfigError, ProxyConfig, Upstream, create_app
from metering_proxy.budget import Budget, load_budget
from metering_proxy.digest import digest_json
from tests.conftest import FakeUpstream, ok_answer, provider_app, read_record, write_budget

BODY = {"model": "gpt-test", "messages": [{"role": "user", "content": "hi"}]}


def post(client: TestClient, episode: str = "e1", body: dict[str, Any] | None = None) -> Any:
    return client.post(f"/episodes/{episode}/v1/chat/completions", json=body or BODY)


def test_a_paid_provider_is_not_forwarded_to_without_a_budget_file(tmp_path: Path) -> None:
    backend = Upstream("provider", "http://upstream/v1", "sk-key")
    with pytest.raises(ConfigError, match="needs a budget file"):
        create_app(ProxyConfig("run-1", tmp_path, backend, None))
    assert not list(tmp_path.glob("*.jsonl")), "no record is made for a refused start"


def test_a_call_is_forwarded_with_the_proxys_key_recorded_and_priced(
    tmp_path: Path, budget: Budget
) -> None:
    upstream = FakeUpstream()
    with TestClient(provider_app(tmp_path, upstream, budget)) as client:
        reply = client.post(
            "/episodes/e1/v1/chat/completions",
            json=BODY,
            headers={"Authorization": "Bearer driver-dummy-key"},
        )
    assert reply.status_code == 200
    assert reply.json() == ok_answer()
    assert upstream.headers[0]["authorization"] == "Bearer sk-proxy-key"
    assert upstream.paths == ["chat/completions"]
    header, call = read_record(tmp_path)
    assert header["budget"]["amendment_record"] == "0027"
    assert header["backend"] == {"kind": "provider", "upstream_url": "http://upstream/v1"}
    assert "sk-proxy-key" not in (tmp_path / "records" / "run-1.jsonl").read_text()
    assert "driver-dummy-key" not in (tmp_path / "records" / "run-1.jsonl").read_text()
    assert call["request_sha256"] == digest_json(BODY)
    assert call["response_sha256"] == digest_json(ok_answer())
    assert call["usage"] == {"input_tokens": 1000, "output_tokens": 500}
    assert call["cost_usd"] == "0.007"
    assert call["episode_spent_usd"] == call["run_spent_usd"] == "0.007"
    assert call["outcome"] == "forwarded"
    assert call["model"] == "gpt-test"
    assert call["wall_ms"] >= 0


def test_the_output_limit_is_set_or_lowered_to_the_budgets_and_the_change_recorded(
    tmp_path: Path, budget: Budget
) -> None:
    upstream = FakeUpstream()
    with TestClient(provider_app(tmp_path, upstream, budget)) as client:
        post(client)
        post(client, body={**BODY, "max_tokens": 50_000})
        post(client, body={**BODY, "max_completion_tokens": 10})
    assert upstream.seen[0]["max_completion_tokens"] == 1000
    assert upstream.seen[1]["max_tokens"] == 1000
    assert upstream.seen[2]["max_completion_tokens"] == 10
    calls = read_record(tmp_path)[1:]
    assert calls[0]["forwarded_request_sha256"] == digest_json(upstream.seen[0])
    assert "forwarded_request_sha256" in calls[1]
    assert "forwarded_request_sha256" not in calls[2]
    assert calls[0]["request_sha256"] == digest_json(BODY), "the digest is of what the SDK sent"


def test_an_episode_cap_refuses_the_call_that_would_pass_it_and_sends_nothing(
    tmp_path: Path,
) -> None:
    # Worst case per call is about 0.0101 USD; each answer costs 0.007 USD.
    budget = load_budget(write_budget(tmp_path, episode="0.02", run="30"))
    upstream = FakeUpstream()
    with TestClient(provider_app(tmp_path, upstream, budget)) as client:
        assert post(client).status_code == 200  # 0.007
        assert post(client).status_code == 200  # 0.014
        refused = post(client)  # 0.014 + 0.0101 > 0.02
        other = post(client, episode="e2")
    assert refused.status_code == 402
    assert refused.json()["error"]["code"] == "fivefold_episode_cap"
    assert other.status_code == 200, "another episode has its own cap"
    assert len(upstream.seen) == 3, "the refused call was not forwarded"
    calls = read_record(tmp_path)[1:]
    assert [c["outcome"] for c in calls] == ["forwarded", "forwarded", "refused", "forwarded"]
    assert calls[2]["refusal"] == "fivefold_episode_cap"
    assert "usage" not in calls[2], "a refused call spent nothing"


def test_a_run_cap_refuses_across_episodes(tmp_path: Path) -> None:
    budget = load_budget(write_budget(tmp_path, episode="1", run="0.02"))
    upstream = FakeUpstream()
    with TestClient(provider_app(tmp_path, upstream, budget)) as client:
        assert post(client, "e1").status_code == 200
        assert post(client, "e2").status_code == 200
        refused = post(client, "e3")
    assert refused.status_code == 402
    assert refused.json()["error"]["code"] == "fivefold_run_cap"
    assert len(upstream.seen) == 2


def test_calls_in_flight_together_cannot_pass_a_cap(tmp_path: Path) -> None:
    budget = load_budget(write_budget(tmp_path, episode="0.015", run="30"))
    upstream = FakeUpstream()
    upstream.delay = True
    app = provider_app(tmp_path, upstream, budget)

    async def both() -> list[int]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://proxy"
        ) as client:
            replies = await asyncio.gather(
                *(client.post("/episodes/e1/v1/chat/completions", json=BODY) for _ in range(2))
            )
        return sorted(r.status_code for r in replies)

    assert asyncio.run(both()) == [200, 402]
    assert len(upstream.seen) == 1


def test_an_answer_without_usage_makes_spend_unknown_and_stops_all_forwarding(
    tmp_path: Path, budget: Budget
) -> None:
    upstream = FakeUpstream()
    upstream.replies = [(200, {"id": "x", "choices": []})]
    with TestClient(provider_app(tmp_path, upstream, budget)) as client:
        assert post(client).status_code == 200, "the answer itself is still returned"
        refused = post(client, "another-episode")
        status = client.get("/status").json()
    assert refused.status_code == 402
    assert refused.json()["error"]["code"] == "fivefold_spend_unknown"
    assert len(upstream.seen) == 1
    assert status["meter"]["spend_unknown"] is not None
    first = read_record(tmp_path)[1]
    assert first["cost_usd"] is None
    assert "no token usage" in first["spend_unknown"]


@pytest.mark.parametrize("status", [400, 429, 500])
def test_an_upstream_error_makes_spend_unknown(tmp_path: Path, budget: Budget, status: int) -> None:
    upstream = FakeUpstream()
    upstream.replies = [(status, {"error": {"message": "no"}})]
    with TestClient(provider_app(tmp_path, upstream, budget)) as client:
        first = post(client)
        second = post(client)
    assert first.status_code == status
    assert first.json() == {"error": {"message": "no"}}, "the provider's error is passed on"
    assert second.json()["error"]["code"] == "fivefold_spend_unknown"
    assert read_record(tmp_path)[1]["outcome"] == "upstream_error"


def test_an_upstream_that_does_not_answer_makes_spend_unknown(
    tmp_path: Path, budget: Budget
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    backend = Upstream("provider", "http://upstream/v1", "sk-proxy-key")
    app = create_app(
        ProxyConfig("run-1", tmp_path / "records", backend, budget),
        httpx.AsyncClient(transport=httpx.MockTransport(refuse)),
    )
    with TestClient(app) as client:
        first = post(client)
        second = post(client)
    assert first.status_code == 502
    assert first.json()["error"]["code"] == "fivefold_upstream_failed"
    assert second.json()["error"]["code"] == "fivefold_spend_unknown"


def test_a_model_missing_from_the_price_file_is_refused(tmp_path: Path, budget: Budget) -> None:
    upstream = FakeUpstream()
    with TestClient(provider_app(tmp_path, upstream, budget)) as client:
        reply = post(client, body={**BODY, "model": "gpt-unlisted"})
    assert reply.status_code == 403
    assert reply.json()["error"]["code"] == "fivefold_model_unpriced"
    assert upstream.seen == []


def test_a_budgeted_run_needs_an_episode(tmp_path: Path, budget: Budget) -> None:
    upstream = FakeUpstream()
    with TestClient(provider_app(tmp_path, upstream, budget)) as client:
        bare = client.post("/v1/chat/completions", json=BODY)
        header = client.post(
            "/v1/chat/completions", json=BODY, headers={"X-Fivefold-Episode": "from-header"}
        )
        bad = post(client, episode="no spaces!")
    assert bare.status_code == 400
    assert bare.json()["error"]["code"] == "fivefold_episode_missing"
    assert header.status_code == 200
    assert bad.status_code == 400
    assert [c["episode"] for c in read_record(tmp_path)[1:]][1] == "from-header"


def test_streaming_and_non_json_bodies_are_refused_and_recorded(
    tmp_path: Path, budget: Budget
) -> None:
    upstream = FakeUpstream()
    with TestClient(provider_app(tmp_path, upstream, budget)) as client:
        streamed = post(client, body={**BODY, "stream": True})
        garbage = client.post("/episodes/e1/v1/responses", content=b"not json")
    assert streamed.json()["error"]["code"] == "fivefold_streaming_unsupported"
    assert garbage.status_code == 400
    assert upstream.seen == []
    calls = read_record(tmp_path)[1:]
    assert calls[1]["request"] is None
    assert len(calls[1]["request_sha256"]) == 64


def test_a_local_backend_without_a_budget_is_free_and_never_unknown(tmp_path: Path) -> None:
    upstream = FakeUpstream()
    upstream.replies = [(200, {"id": "x", "choices": []}), (200, ok_answer())]
    with TestClient(provider_app(tmp_path, upstream, None, kind="local")) as client:
        first = client.post("/v1/chat/completions", json={"model": "qwen3:8b", "messages": []})
        second = client.post("/v1/chat/completions", json={"model": "qwen3:8b", "messages": []})
    assert first.status_code == second.status_code == 200
    calls = read_record(tmp_path)[1:]
    assert calls[0]["episode"] == "default"
    assert calls[0]["cost_usd"] == calls[1]["cost_usd"] == "0"
    assert calls[0]["usage"] is None
    assert calls[1]["usage"] == {"input_tokens": 1000, "output_tokens": 500}
    assert upstream.seen[0] == {"model": "qwen3:8b", "messages": []}, "forwarded unchanged"


def test_a_free_priced_model_never_makes_spend_unknown(tmp_path: Path, budget: Budget) -> None:
    upstream = FakeUpstream()
    upstream.replies = [(200, {"id": "x", "choices": []})]
    with TestClient(provider_app(tmp_path, upstream, budget)) as client:
        assert post(client, body={**BODY, "model": "free-model"}).status_code == 200
        assert post(client).status_code == 200
        assert client.get("/status").json()["meter"]["spend_unknown"] is None


def test_a_record_file_that_exists_is_not_overwritten(tmp_path: Path, budget: Budget) -> None:
    upstream = FakeUpstream()
    provider_app(tmp_path, upstream, budget)
    with pytest.raises(FileExistsError):
        provider_app(tmp_path, upstream, budget)
