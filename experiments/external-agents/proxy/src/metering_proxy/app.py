"""The proxy's HTTP application.

Serves `POST /v1/chat/completions` and `POST /v1/responses`, also under
`/episodes/{episode}/v1/...`, and `GET /healthz` and `GET /status`. Every call to the two
POST endpoints is recorded, refusals included. Streaming is not supported (400).

Checked in fastapi 0.162.7 and starlette 1.10.0: `FastAPI()`, `app.post(path)`,
`app.get(path)`, `FastAPI(lifespan=)`, `Request.body()` (a coroutine),
`Request.headers`, `JSONResponse(content, status_code=)`; httpx 0.28.1:
`AsyncClient(timeout=)`, `client.post(url, content=, headers=)`,
`Response.status_code`, `Response.is_success`, `Response.json()`, `httpx.HTTPError`.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from fivefold.domain.scenario import scenario_digest
from fivefold.harness.clock import wall_ms
from metering_proxy.budget import (
    Budget,
    Meter,
    Refusal,
    Reservation,
    estimate_input_tokens,
)
from metering_proxy.digest import canonical_json, digest_bytes, digest_json
from metering_proxy.record import RunRecord
from metering_proxy.scripted_backend import CHAT, RESPONSES, ScriptedBackend

EPISODE_HEADER = "X-Fivefold-Episode"
DEFAULT_EPISODE = "default"
_EPISODE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_PATHS = {CHAT: "chat/completions", RESPONSES: "responses"}


class ConfigError(ValueError):
    """A run configuration the proxy refuses to start with."""


@dataclass(frozen=True)
class Upstream:
    """A provider (paid, needs a budget) or a local OpenAI-compatible server."""

    kind: Literal["provider", "local"]
    base_url: str
    """The upstream base URL, including its version path, such as https://api.openai.com/v1."""
    api_key: str | None
    """The key the proxy sends upstream. The drivers never see it."""
    timeout_s: float = 600.0


@dataclass(frozen=True)
class ScriptedConfig:
    """The scripted backend's scenario, for the record."""

    backend: ScriptedBackend
    scenario_path: str
    configuration: str


@dataclass(frozen=True)
class ProxyConfig:
    """One run: its id, where its record goes, its one backend, and its budget."""

    run_id: str
    record_dir: Path
    backend: Upstream | ScriptedConfig
    budget: Budget | None = None


class _Passed(Refusal):
    """An upstream error answer passed through to the SDK with its own status."""

    def __init__(self, status: int, answer: dict[str, Any]) -> None:
        super().__init__(status, "upstream_error", json.dumps(answer))
        self.answer = answer


def _usage(api: str, answer: object) -> tuple[int, int] | None:
    """(input, output) tokens an upstream answer reports, or None if it reports none."""
    usage = answer.get("usage") if isinstance(answer, dict) else None
    if not isinstance(usage, dict):
        return None
    names = (
        ("prompt_tokens", "completion_tokens") if api == CHAT else ("input_tokens", "output_tokens")
    )
    values = [usage.get(name) for name in names]
    if all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in values):
        return values[0], values[1]  # type: ignore[return-value]
    return None


def limit_output(api: str, body: dict[str, Any], ceiling: int) -> tuple[dict[str, Any], int, bool]:
    """The request with its output limit set or lowered to `ceiling`: returns the body to
    send, the limit in force and whether the body changed."""
    fields = ("max_completion_tokens", "max_tokens") if api == CHAT else ("max_output_tokens",)
    sent = dict(body)
    present = [f for f in fields if f in sent]
    for name in present:
        value = sent[name]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise Refusal(400, "invalid_request", f"{name} must be a positive integer")
    if not present:
        sent[fields[0]] = ceiling
        return sent, ceiling, True
    changed = False
    for name in present:
        if sent[name] > ceiling:
            sent[name] = ceiling
            changed = True
    return sent, max(sent[name] for name in present), changed


class Proxy:
    """The proxy's state: the record, the meter and the backend."""

    def __init__(self, config: ProxyConfig, client: httpx.AsyncClient | None) -> None:
        backend = config.backend
        budget = config.budget
        if isinstance(backend, Upstream) and backend.kind == "provider" and budget is None:
            raise ConfigError(
                "a paid provider needs a budget file: the proxy forwards nothing without one"
            )
        self.config = config
        self.meter = Meter(budget.file.episode_cap_usd, budget.file.run_cap_usd) if budget else None
        self.client = client
        if isinstance(backend, Upstream) and client is None:
            self.client = httpx.AsyncClient(timeout=backend.timeout_s)
        self.record = RunRecord(config.record_dir / f"{config.run_id}.jsonl", self._header())

    def _header(self) -> dict[str, Any]:
        config, backend = self.config, self.config.backend
        header: dict[str, Any] = {"run_id": config.run_id}
        if isinstance(backend, Upstream):
            header["backend"] = {"kind": backend.kind, "upstream_url": backend.base_url}
        else:
            header["backend"] = {
                "kind": "scripted",
                "scenario": backend.scenario_path,
                "scenario_sha256": scenario_digest(backend.backend.scenario),
                "configuration": backend.configuration,
                "mode": backend.backend.mode.value,
                "rank": backend.backend.rank,
            }
        header["budget"] = config.budget.header() if config.budget else None
        return header

    # One call ---------------------------------------------------------------------------

    async def handle(self, api: str, request: Request, episode: str | None) -> JSONResponse:
        started = wall_ms()
        raw = await request.body()
        line: dict[str, Any] = {"endpoint": f"/v1/{_PATHS[api]}", "request_bytes": len(raw)}
        episode_id = episode or request.headers.get(EPISODE_HEADER)
        status, answer = 200, None
        try:
            episode_id = self._episode(episode_id)
            line["episode"] = episode_id
            body = self._parse(raw, line)
            answer = await self._answer(api, body, episode_id, line)
            line["outcome"] = (
                "scripted" if isinstance(self.config.backend, ScriptedConfig) else "forwarded"
            )
        except Refusal as refusal:
            status = refusal.status
            if isinstance(refusal, _Passed):
                answer = refusal.answer
                line["outcome"] = "upstream_error"
            else:
                answer = {
                    "error": {
                        "message": refusal.message,
                        "type": "fivefold_proxy_error",
                        "code": refusal.code,
                    }
                }
                line["outcome"] = "refused"
                line["refusal"] = refusal.code
        line.setdefault("episode", episode_id)
        line.setdefault("request_sha256", digest_bytes(raw))
        line["status"] = status
        line["response"] = answer
        line["response_sha256"] = digest_json(answer)
        line["wall_ms"] = round(wall_ms() - started, 3)
        if self.meter is not None:
            line["run_spent_usd"] = str(self.meter.spent_run)
            line["episode_spent_usd"] = str(self.meter.episode_spent(str(line["episode"])))
        self.record.call(line)
        return JSONResponse(answer, status_code=status)

    def _episode(self, episode: str | None) -> str:
        if episode is None:
            if self.meter is not None:
                raise Refusal(
                    400,
                    "fivefold_episode_missing",
                    f"a budgeted run needs an episode: use /episodes/<id>/v1 or {EPISODE_HEADER}",
                )
            return DEFAULT_EPISODE
        if _EPISODE.fullmatch(episode) is None:
            raise Refusal(
                400, "fivefold_episode_invalid", "an episode id is 1 to 128 of A-Za-z0-9._:-"
            )
        return episode

    @staticmethod
    def _parse(raw: bytes, line: dict[str, Any]) -> dict[str, Any]:
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        if not isinstance(body, dict):
            line["request"] = None
            line["request_sha256"] = digest_bytes(raw)
            raise Refusal(400, "invalid_request", "the body must be a JSON object")
        line["request"] = body
        line["request_sha256"] = digest_json(body)
        line["model"] = body.get("model") if isinstance(body.get("model"), str) else None
        if body.get("stream"):
            raise Refusal(400, "fivefold_streaming_unsupported", "streaming is not supported")
        return body

    async def _answer(
        self, api: str, body: dict[str, Any], episode: str, line: dict[str, Any]
    ) -> dict[str, Any]:
        backend = self.config.backend
        if isinstance(backend, ScriptedConfig):
            line["usage"] = {"input_tokens": 0, "output_tokens": 0}
            line["cost_usd"] = "0"
            return backend.backend.answer(api, body, line["request_sha256"])
        assert self.client is not None
        budget, meter = self.config.budget, self.meter
        hold: Reservation | None = None
        sent = body
        if budget is not None and meter is not None:
            model = body.get("model")
            if not isinstance(model, str) or not model:
                raise Refusal(400, "invalid_request", "a budgeted run needs a model name")
            price = budget.price(model)
            sent, limit, changed = limit_output(api, body, budget.file.max_output_tokens)
            if changed:
                line["forwarded_request_sha256"] = digest_json(sent)
            tokens = estimate_input_tokens(
                len(canonical_json(sent)), budget.file.request_bytes_per_token
            )
            worst = price.cost_usd(tokens, limit)
            line["worst_case_usd"] = str(worst)
            hold = meter.reserve(episode, price, worst)
        try:
            reply = await self.client.post(
                f"{backend.base_url.rstrip('/')}/{_PATHS[api]}",
                content=canonical_json(sent),
                headers=self._headers(backend),
            )
        except BaseException as error:
            self._settle(
                hold, None, f"a call ended without an answer ({type(error).__name__})", line
            )
            if isinstance(error, httpx.HTTPError):
                raise Refusal(
                    502,
                    "fivefold_upstream_failed",
                    f"the backend did not answer: {type(error).__name__}",
                ) from None
            raise
        try:
            answer = reply.json()
        except ValueError:
            answer = None
        usage = _usage(api, answer) if reply.is_success else None
        self._settle(
            hold, usage, f"an answer (HTTP {reply.status_code}) reported no token usage", line
        )
        if not isinstance(answer, dict):
            raise Refusal(
                502,
                "fivefold_upstream_invalid",
                f"the backend answered HTTP {reply.status_code} without a JSON object",
            )
        if not reply.is_success:
            raise _Passed(reply.status_code, answer)
        return answer

    @staticmethod
    def _headers(backend: Upstream) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if backend.api_key:
            headers["Authorization"] = f"Bearer {backend.api_key}"
        return headers

    def _settle(
        self,
        hold: Reservation | None,
        usage: tuple[int, int] | None,
        why: str,
        line: dict[str, Any],
    ) -> None:
        if hold is None or self.meter is None:
            line["usage"] = _tokens(usage)
            line["cost_usd"] = "0"
            return
        cost = self.meter.settle(hold, usage, why)
        line["usage"] = _tokens(usage)
        line["cost_usd"] = None if cost is None else str(cost)
        if cost is not None:
            budget = self.config.budget
            assert budget is not None
            if self.meter.episode_spent(hold.episode) > budget.file.episode_cap_usd:
                line["cap_passed"] = "episode"
            if self.meter.spent_run > budget.file.run_cap_usd:
                line["cap_passed"] = "run"
        if self.meter.unknown is not None:
            line["spend_unknown"] = self.meter.unknown

    async def close(self) -> None:
        self.record.close()
        if self.client is not None:
            await self.client.aclose()

    def status(self) -> dict[str, Any]:
        backend = self.config.backend
        return {
            "run_id": self.config.run_id,
            "backend": backend.kind if isinstance(backend, Upstream) else "scripted",
            "calls": self.record.seq,
            "meter": self.meter.snapshot() if self.meter else None,
        }


def _tokens(usage: tuple[int, int] | None) -> dict[str, int] | None:
    return None if usage is None else {"input_tokens": usage[0], "output_tokens": usage[1]}


def create_app(config: ProxyConfig, client: httpx.AsyncClient | None = None) -> FastAPI:
    """Build the application for one run. `client` replaces the upstream HTTP client (tests)."""
    proxy = Proxy(config, client)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await proxy.close()

    app = FastAPI(
        title="FiveFold metering proxy",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.proxy = proxy

    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> JSONResponse:
        return await proxy.handle(CHAT, request, None)

    @app.post("/v1/responses")
    async def responses(request: Request) -> JSONResponse:
        return await proxy.handle(RESPONSES, request, None)

    @app.post("/episodes/{episode}/v1/chat/completions")
    async def episode_chat(episode: str, request: Request) -> JSONResponse:
        return await proxy.handle(CHAT, request, episode)

    @app.post("/episodes/{episode}/v1/responses")
    async def episode_responses(episode: str, request: Request) -> JSONResponse:
        return await proxy.handle(RESPONSES, request, episode)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/status")
    async def status() -> dict[str, Any]:
        return proxy.status()

    return app
