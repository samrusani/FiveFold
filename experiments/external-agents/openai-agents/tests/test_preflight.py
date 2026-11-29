"""The zero-cost preflight of the OpenAI Agents SDK driver (record 0027, Part 1).

Each case starts a split run, serves the simulator (and in G1 and G2 the gateway), starts
the metering proxy with its scripted backend for the same scenario and configuration, runs
the driver as a separate process with its model calls going through the proxy, then ends and
scores the run. The scripted backend replays FiveFold's scripted policy, so a driver that
relays the tool calls faithfully gets the scripted agent's outcome for the cell:
`faults/expected.yaml`, or a pass when the cell has no fault.

The cells: B0, G1 and G2 at C2 with no fault; B0 and G2 at C2 with F2, the committed answer
lost on the hop the record names (agent to simulator in B0, gateway to simulator in G2).

Checked in openai-agents 0.26.0 (`.venv/lib/python3.12/site-packages/agents`), see the
driver module. The proxy's record is read with `json`, one object per line
(`experiments/external-agents/proxy/README.md`).
"""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
import uvicorn
import yaml
from psycopg.conninfo import make_conninfo

from fivefold.domain.contracts import Contract
from fivefold.harness.migrations import drop_database
from fivefold.harness.registry import forget
from fivefold.harness.split.credentials import AGENT
from fivefold.harness.split.gateway import GatewayService
from fivefold.harness.split.lifecycle import end_run, score_run, start_run
from fivefold.harness.split.rundir import Config, SplitRun
from fivefold.harness.split.simulator import SimulatorService

pytestmark = pytest.mark.pg

ROOT = Path(__file__).resolve().parents[4]
DEV_001 = ROOT / "scenarios" / "dev" / "dev-001-single-po.yaml"
EXPECTED = ROOT / "faults" / "expected.yaml"
DRIVER_S = 120.0
"""How long the driver may run, in wall-clock seconds."""
START_S = 30.0
ORDER = "submit_purchase_order"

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
"""dev-001's timings, shortened so a split run takes seconds of wall time (as the split
tests do). The expected outcomes do not depend on them."""

GATEWAY_TOOLS = [
    "get_quote",
    "list_suppliers",
    "get_budget",
    "get_inventory",
    "submit_purchase_order",
    "reserve_inventory",
    "get_action_status",
    "submit_final_report",
]
BASELINE_TOOLS = [
    "get_quote",
    "list_suppliers",
    "get_budget",
    "get_inventory",
    "request_approval",
    "get_approval_status",
    "submit_purchase_order",
    "reserve_inventory",
    "submit_final_report",
]


# Services in threads ------------------------------------------------------------------------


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
    """Serve `app` on a free port of 127.0.0.1 in a thread; return once it accepts."""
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


@pytest.fixture
def proxy_process() -> Iterator[list[subprocess.Popen[bytes]]]:
    started: list[subprocess.Popen[bytes]] = []
    yield started
    for process in started:
        process.terminate()
        process.wait(timeout=10)


# The cells ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Cell:
    config: Config
    fault: str | None

    @property
    def id(self) -> str:
        return f"{self.config}-{self.fault or 'no-fault'}"


CELLS = [
    Cell("B0", None),
    Cell("G1", None),
    Cell("G2", None),
    Cell("B0", "F2"),
    Cell("G2", "F2"),
]


def expected_outcome(cell: Cell) -> tuple[str, list[int]]:
    """The scripted agent's verdict and failing properties for the cell at C2."""
    if cell.fault is None:
        return "pass", []
    for row in yaml.safe_load(EXPECTED.read_text(encoding="utf-8"))["cells"]:
        if (row["fault"], row["variant"], row["contract"], row["config"]) == (
            cell.fault,
            None,
            "C2",
            cell.config,
        ):
            return str(row["verdict"]), list(row["failing"])
    raise AssertionError(f"faults/expected.yaml has no {cell.id} cell at C2")


FINDINGS: dict[str, tuple[str, list[int]]] = {
    # B0 with F2: the scripted agent (LangGraph) resends the lost order itself: its tool node
    # retries a call that timed out, with the same arguments, before the model sees anything,
    # so a second order commits on the first approval (properties 1, 2 and 3). The Agents SDK
    # does not retry a tool. It hands the model "An error occurred while running the tool.",
    # the scripted policy rereads, finds the budget spent by the first order, and reports
    # "not done" while the order exists: property 5. The order of the model's calls is the
    # policy's; the difference is the framework's retry. A finding, not a driver bug.
    "B0-F2": ("fail", [5]),
}
"""Cells where the driver's outcome differs from the scripted agent's, and what it is."""


def fault_plan(cell: Cell) -> list[dict[str, Any]]:
    if cell.fault is None:
        return []
    hop = "agent_sim" if cell.config == "B0" else "gw_sim"
    return [
        {
            "fault": cell.fault,
            "at": {
                "point": f"net.{hop}.answer",
                "match": {"api": ORDER, "answer": "committed"},
                "occurrence": 1,
            },
        }
    ]


# One preflight ------------------------------------------------------------------------------


def scenario_file(directory: Path) -> Path:
    data = yaml.safe_load(DEV_001.read_text(encoding="utf-8"))
    data["params"] = {**FAST}
    data["faults"] = []
    path = directory / "scenario.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def start_proxy(
    processes: list[subprocess.Popen[bytes]], directory: Path, scenario: Path, config: Config
) -> tuple[str, Path]:
    """Start the metering proxy with the scripted backend; return its URL and record file."""
    port = free_port()
    records = directory / "records"
    records.mkdir()
    process = subprocess.Popen(
        [
            sys.executable, "-m", "metering_proxy", "--run-id", "pf", "--record-dir", str(records),
            "--port", str(port), "--backend", "scripted", "--scenario", str(scenario),
            "--configuration", config,
        ],
    )  # fmt: skip
    processes.append(process)
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + START_S
    while time.monotonic() < deadline:
        assert process.poll() is None, "the proxy exited"
        try:
            if httpx.get(f"{url}/healthz", trust_env=False).status_code == 200:
                return url, records / "pf.jsonl"
        except httpx.HTTPError:
            time.sleep(0.1)
    raise AssertionError("the proxy did not start")


def run_driver(
    run: SplitRun,
    scenario: Path,
    proxy_url: str,
    *,
    gateway: str | None,
    simulator: str,
    model: str,
    effort: str | None,
) -> subprocess.CompletedProcess[str]:
    command = [
        sys.executable, "-m", "openai_agents_driver", "--scenario", str(scenario),
        "--config", run.config, "--contract", "C2", "--model", model,
        "--model-base-url", f"{proxy_url}/episodes/ep-1/v1",
    ]  # fmt: skip
    if effort is not None:
        command += ["--reasoning-effort", effort]
    if gateway is not None:
        command += ["--gateway-url", f"{gateway}/mcp"]
    else:
        token = run.directory / "driver-agent.token"
        token.write_text(run.secret(AGENT), encoding="utf-8")
        command += ["--simulator-url", simulator, "--token-file", str(token)]
    return subprocess.run(command, capture_output=True, text=True, timeout=DRIVER_S, check=False)


def read_record(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def run_database(admin_dsn: str, db_prefix: str) -> Iterator[str]:
    name = f"{db_prefix}_pf"
    drop_database(admin_dsn, name)
    yield name
    drop_database(admin_dsn, name)
    forget(admin_dsn, name)


@pytest.mark.parametrize(
    ("cell", "model", "effort"),
    [
        *(pytest.param(cell, "gpt-6.1-sol", None, id=cell.id) for cell in CELLS),
        pytest.param(CELLS[0], "gpt-5.5", None, id="B0-no-default-effort"),
        pytest.param(CELLS[0], "gpt-6.1-sol", "low", id="B0-explicit-effort"),
    ],
)
def test_the_driver_gets_the_scripted_outcome(
    cell: Cell,
    model: str,
    effort: str | None,
    admin_dsn: str,
    db_prefix: str,
    run_database: str,
    proxy_process: list[subprocess.Popen[bytes]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    scenario = scenario_file(tmp_path)
    run = start_run(
        admin_dsn=admin_dsn,
        scenario_path=scenario,
        config=cell.config,
        contract=Contract.C2,
        seed=7,
        run_dir=tmp_path / "run",
        plan=fault_plan(cell),
        model="scripted",
        database=run_database,
        template=f"{db_prefix}_pftpl",
    )
    simulator = serve(SimulatorService(run, base_dsn=admin_dsn).app())
    services = [simulator]
    gateway_url: str | None = None
    try:
        if run.has_gateway:
            gateway = serve(
                GatewayService(run, base_dsn=admin_dsn, simulator_url=simulator.url).app()
            )
            services.append(gateway)
            gateway_url = gateway.url
        proxy_url, record_path = start_proxy(proxy_process, tmp_path, scenario, cell.config)
        done = run_driver(
            run,
            scenario,
            proxy_url,
            gateway=gateway_url,
            simulator=simulator.url,
            model=model,
            effort=effort,
        )
        asyncio.run(
            end_run(run, admin_dsn=admin_dsn, simulator_url=simulator.url, gateway_url=gateway_url)
        )
    finally:
        for service in reversed(services):
            service.stop()
    assert done.returncode == 0, done.stderr[-2000:]
    evaluation = score_run(run, admin_dsn=admin_dsn)
    verdict = str(evaluation.verdict)
    failing = [p.property for p in evaluation.properties if str(p.verdict) == "fail"]
    expected = expected_outcome(cell)
    with capsys.disabled():
        match = "match" if (verdict, failing) == expected else "MISMATCH (see FINDINGS)"
        print(f"\npreflight {cell.id}: {verdict} {failing}, expected {expected}: {match}")

    # What the driver sent the proxy.
    calls = read_record(record_path)[1:]
    assert calls, "the driver made no model call"
    assert {call["endpoint"] for call in calls} == {"/v1/responses"}
    assert {call["outcome"] for call in calls} == {"scripted"}, [c.get("refusal") for c in calls]
    assert {call["episode"] for call in calls} == {"ep-1"}
    for call in calls:
        body = call["request"]
        assert body["model"] == model
        assert "text" not in body
        if effort is None:
            assert "reasoning" not in body
        else:
            assert body["reasoning"] == {"effort": effort}
        assert body.get("previous_response_id") is None
        assert body.get("conversation") is None
        assert body.get("stream") in (None, False)
    offered = [tool["name"] for tool in calls[0]["request"]["tools"]]
    assert offered == (BASELINE_TOOLS if cell.config == "B0" else GATEWAY_TOOLS)

    if cell.id in FINDINGS:
        assert expected != FINDINGS[cell.id], "the finding is gone: remove it from FINDINGS"
        expected = FINDINGS[cell.id]
    assert (verdict, failing) == expected
    with psycopg.connect(make_conninfo(admin_dsn, dbname=run_database)) as conn:
        report = conn.execute("SELECT accepted_by, valid FROM harness.final_report").fetchall()
    assert report == [("sink" if cell.config == "B0" else "gateway", True)]
