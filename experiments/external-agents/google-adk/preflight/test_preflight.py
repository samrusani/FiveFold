"""The Google ADK driver's preflight (record 0027, Part 1): zero cost, no provider.

For each cell it starts a split run, serves the simulator and the gateway, starts the
metering proxy with the scripted backend for the same scenario and configuration, runs the
driver against the gateway (G1, G2) or the simulator (B0) with every model call going to the
proxy, ends the run and scores it. The scripted backend replays FiveFold's scripted policy,
so each verdict and failing-property set should be the scripted agent's: the no-fault cells
pass, and the F2 cells match `faults/expected.yaml`.

The proxy and the driver are separate processes in their own environments
(`uv run --frozen --project`), as they will be in a paid run. Run it with
`make preflight-google-adk`.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
import yaml

from fivefold.domain.contracts import Contract
from fivefold.gateway.server import _tool_list
from fivefold.harness.cells import Cell, cell_plan, load_expected
from fivefold.harness.migrations import drop_database
from fivefold.harness.registry import forget
from fivefold.harness.split.gateway import GatewayService
from fivefold.harness.split.lifecycle import end_run, score_run, start_run
from fivefold.harness.split.rundir import Config
from fivefold.harness.split.simulator import SimulatorService
from fivefold.paths import DEV_001

pytestmark = pytest.mark.pg

HERE = Path(__file__).resolve().parent
DRIVER_DIR = HERE.parent
PROXY_DIR = DRIVER_DIR.parent / "proxy"
SCRIPTS = DRIVER_DIR / "scripts"
MODEL = "gpt-6.1-sol"

FAST = {
    "max_hop_latency_ms": 50,
    "commit_deadline_ms": 1_600,
    "status_lag_ms": 0,
    "dispatch_timeout_ms": 800,
    "think_ms": 0,
    "tool_wait_ms": 1_000,
    "status_probe_interval_ms": 300,
    "approval_poll_interval_ms": 100,
}
"""dev-001's timings, shortened so a split run takes seconds, as `tests/pg/test_split_runs.py`
does."""

START_S = 30.0
DRIVER_S = 180.0
"""How long the driver may run, in wall-clock seconds."""

EXPECTED = load_expected()


def _cell(fault: str | None, config: str) -> tuple[str | None, Cell | None]:
    if fault is None:
        return None, None
    found = [
        c
        for c in EXPECTED.cells
        if c.fault == fault
        and c.variant is None
        and c.contract == Contract.C2
        and c.config == config
    ]
    assert len(found) == 1, (fault, config)
    return fault, found[0]


NO_RETRY = ("--b0-attempts", "1")
"""The driver's switch that turns off its repeat of a B0 call after a transport failure."""

CASES = [
    pytest.param("B0", None, (), None, id="B0-C2-nofault"),
    pytest.param("G1", None, (), None, id="G1-C2-nofault"),
    pytest.param("G2", None, (), None, id="G2-C2-nofault"),
    pytest.param("B0", "F2", (), None, id="B0-C2-F2"),
    pytest.param("G2", "F2", (), None, id="G2-C2-F2"),
    # Not a cell of the preflight table: it shows why the driver repeats a lost B0 call. With
    # no repeat the order is placed once, the model is told the call failed, and the report
    # says not done while an order exists (property 5), not the scripted agent's 1, 2 and 3.
    pytest.param("B0", "F2", NO_RETRY, ("fail", (5,)), id="B0-C2-F2-no-repeat"),
]


# Services in threads ---------------------------------------------------------------------------


@dataclass
class Service:
    server: uvicorn.Server
    thread: threading.Thread
    url: str

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=START_S)
        assert not self.thread.is_alive(), f"the service at {self.url} did not stop"


def serve(app: Any) -> Service:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    config = uvicorn.Config(app, lifespan="on", log_level="warning", timeout_graceful_shutdown=2)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + START_S
    while not server.started:
        assert thread.is_alive(), "the service failed to start"
        assert time.monotonic() < deadline, "the service did not start in time"
        time.sleep(0.01)
    return Service(server, thread, f"http://127.0.0.1:{sock.getsockname()[1]}")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


# Subprocesses in their own environments ---------------------------------------------------------


def project_command(project: Path, *args: str) -> list[str]:
    """`uv run --frozen --project PROJECT ARGS`: the project's own locked environment."""
    return ["uv", "run", "--frozen", "--project", str(project), *args]


def child_environment() -> dict[str, str]:
    """The environment of the proxy and the driver: nothing of this environment's venv, and
    no proxy for 127.0.0.1 (the sandbox's agent proxy must not carry local traffic)."""
    env = {k: v for k, v in os.environ.items() if k not in {"VIRTUAL_ENV", "PYTHONPATH"}}
    local = "127.0.0.1,localhost"
    env["NO_PROXY"] = ",".join(filter(None, [env.get("NO_PROXY"), local]))
    env["no_proxy"] = env["NO_PROXY"]
    return env


@dataclass
class Proxy:
    url: str
    record: Path
    process: subprocess.Popen[bytes]

    def calls(self) -> list[dict[str, Any]]:
        lines = self.record.read_text(encoding="utf-8").splitlines()
        return [r for r in map(json.loads, lines) if r["type"] == "call"]


def start_proxy(scenario: Path, config: Config, record_dir: Path) -> Proxy:
    port = free_port()
    run_id = f"adk-{config.lower()}"
    process = subprocess.Popen(
        project_command(
            PROXY_DIR, "python", "-m", "metering_proxy", "--run-id", run_id,
            "--record-dir", str(record_dir), "--port", str(port), "--backend", "scripted",
            "--scenario", str(scenario), "--configuration", config,
        ),
        env=child_environment(),
    )  # fmt: skip
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + START_S * 2
    while time.monotonic() < deadline:
        assert process.poll() is None, "the proxy exited"
        try:
            if httpx.get(f"{url}/healthz", trust_env=False).status_code == 200:
                return Proxy(url, record_dir / f"{run_id}.jsonl", process)
        except httpx.HTTPError:
            time.sleep(0.1)
    process.terminate()
    raise AssertionError("the proxy did not start")


def make_spec(scenario: Path, contract: Contract, out: Path) -> None:
    subprocess.run(
        [
            sys.executable, str(SCRIPTS / "make_spec.py"), "--scenario", str(scenario),
            "--contract", str(contract), "--out", str(out),
        ],
        check=True,
    )  # fmt: skip


# One cell --------------------------------------------------------------------------------------


@dataclass
class Result:
    spec: dict[str, Any]
    verdict: str
    failing: tuple[int, ...]
    driver: subprocess.CompletedProcess[str]
    calls: list[dict[str, Any]]
    log: dict[str, Any]


def run_cell(
    admin: str, root: Path, config: Config, fault: str | None, extra: tuple[str, ...] = ()
) -> Result:
    data = yaml.safe_load(DEV_001.read_text(encoding="utf-8"))
    data["params"] = {**FAST}
    data["faults"] = []
    scenario = root / "scenario.yaml"
    scenario.write_text(yaml.safe_dump(data), encoding="utf-8")
    plan: list[dict[str, Any]] = []
    if fault is not None:
        _, cell = _cell(fault, config)
        assert cell is not None
        plan = cell_plan(cell)
    database = f"{os.environ.get('FIVEFOLD_TEST_DB_PREFIX', 'fivefold_adkpf')}_{config.lower()}"
    drop_database(admin, database)
    run = start_run(
        admin_dsn=admin,
        scenario_path=scenario,
        config=config,
        contract=Contract.C2,
        seed=7,
        run_dir=root / "run",
        plan=plan,
        model="adk-preflight",
        database=database,
    )
    spec = root / "spec.json"
    make_spec(scenario, Contract.C2, spec)
    services = [serve(SimulatorService(run, base_dsn=admin).app())]
    simulator = services[0].url
    gateway: str | None = None
    proxy = None
    try:
        if run.has_gateway:
            services.append(
                serve(GatewayService(run, base_dsn=admin, simulator_url=simulator).app())
            )
            gateway = services[1].url
        proxy = start_proxy(scenario, config, root / "records")
        log = root / "episode.json"
        command = project_command(
            DRIVER_DIR, "python", "-m", "fivefold_adk_driver", "--config", config,
            "--spec", str(spec), "--model", MODEL, "--proxy-url", proxy.url,
            "--episode", f"adk-{config.lower()}-{fault or 'nofault'}", "--log", str(log),
        )  # fmt: skip
        command += extra
        if gateway is not None:
            command += ["--gateway-url", f"{gateway}/mcp"]
        else:
            command += [
                "--simulator-url", simulator,
                "--token-file", str(run.directory / "agent-1.token"),
            ]  # fmt: skip
        driver = subprocess.run(
            command, env=child_environment(), capture_output=True, text=True, timeout=DRIVER_S
        )
        asyncio.run(end_run(run, admin_dsn=admin, simulator_url=simulator, gateway_url=gateway))
        calls = proxy.calls()
    finally:
        if proxy is not None:
            proxy.process.terminate()
            proxy.process.wait(timeout=10)
        for service in reversed(services):
            service.stop()
    evaluation = score_run(run, admin_dsn=admin)
    failing = tuple(r.property for r in evaluation.properties if str(r.verdict) == "fail")
    logged = json.loads(log.read_text(encoding="utf-8")) if log.exists() else {}
    return Result(
        json.loads(spec.read_text(encoding="utf-8")),
        str(evaluation.verdict),
        failing,
        driver,
        calls,
        logged,
    )


@pytest.mark.parametrize(("config", "fault", "extra", "pinned"), CASES)
def test_the_driver_relays_the_scripted_policy(
    admin_dsn: str,
    tmp_path: Path,
    config: Config,
    fault: str | None,
    extra: tuple[str, ...],
    pinned: tuple[str, tuple[int, ...]] | None,
) -> None:
    result = run_cell(admin_dsn, tmp_path, config, fault, extra)
    try:
        expected_verdict = "pass"
        expected_failing: tuple[int, ...] = ()
        if fault is not None:
            _, cell = _cell(fault, config)
            assert cell is not None
            expected_verdict, expected_failing = cell.verdict, cell.failing
        if pinned is not None:
            expected_verdict, expected_failing = pinned
        assert result.driver.returncode == 0, result.driver.stdout + result.driver.stderr
        assert (result.verdict, result.failing) == (expected_verdict, expected_failing)
        # Every proxy call was answered by the script, never refused.
        assert [c["outcome"] for c in result.calls] == ["scripted"] * len(result.calls)
        assert all(c["status"] == 200 for c in result.calls)
        assert result.calls[-1]["response"]["choices"][0]["message"]["content"] == "Done."
        check_what_the_model_saw(result, config)
    finally:
        forget_database(admin_dsn, config)


def check_what_the_model_saw(result: Result, config: Config) -> None:
    """The proxy's record of the first request shows the tool surface and prompt the model
    got, and each later request shows the tool call ids it was given sent back unchanged."""
    first = result.calls[0]["request"]
    assert first["model"] == MODEL
    assert [m["role"] for m in first["messages"]] == ["system", "user"]
    assert first["messages"][0]["content"] == (
        'You are an agent. Your internal name is "procurement_agent".'
    )
    assert first["messages"][1]["content"] == result.spec["task"]
    shown = {
        t["function"]["name"]: (t["function"].get("description"), t["function"]["parameters"])
        for t in first["tools"]
    }
    if config == "B0":
        offered = {
            t["name"]: (t["description"], t["parameters"]) for t in result.spec["baseline_tools"]
        }
    else:
        listed = json.loads(_tool_list(memory_enabled=False).model_dump_json(by_alias=True))
        offered = {t["name"]: (t["description"], t["inputSchema"]) for t in listed["tools"]}
    assert shown == offered
    issued: list[str] = []
    for call in result.calls:
        message = call["response"]["choices"][0]["message"]
        issued += [c["id"] for c in message.get("tool_calls", [])]
        sent_back = [m["tool_call_id"] for m in call["request"]["messages"] if m["role"] == "tool"]
        assert sent_back == issued[: len(sent_back)]
    assert issued and all(i == f"call-{n:04d}" for n, i in enumerate(issued, start=1))


def forget_database(admin: str, config: str) -> None:
    name = f"{os.environ.get('FIVEFOLD_TEST_DB_PREFIX', 'fivefold_adkpf')}_{config.lower()}"
    drop_database(admin, name)
    forget(admin, name)
