"""The CrewAI driver's preflight: the scripted policy through CrewAI, end to end, at no cost.

For each cell the test starts a split run, serves the simulator and the gateway, starts the
metering proxy with the scripted backend, runs the driver (its own environment, its own
process) against the gateway or the simulator with every model call going through the
proxy, ends the run and scores it. The scripted backend replays FiveFold's scripted
policy, so the verdict and failing properties must be the scripted agent's outcome for the
cell: `faults/expected.yaml` for F2, a pass with no fault.

Run it with `make preflight-crewai`. It starts `uv run --frozen` for the proxy and for the
driver, so both projects must be synced (the make target does that).
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import socket
import subprocess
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
from fivefold.harness.split.rundir import SplitRun
from fivefold.harness.split.simulator import SimulatorService

pytestmark = pytest.mark.pg

ROOT = Path(__file__).resolve().parents[4]
DRIVER = ROOT / "experiments" / "external-agents" / "crewai"
PROXY = ROOT / "experiments" / "external-agents" / "proxy"
DEV_001 = ROOT / "scenarios" / "dev" / "dev-001-single-po.yaml"
EXPECTED = ROOT / "faults" / "expected.yaml"
ORDER = "submit_purchase_order"
MODEL = "gpt-6.1-sol"

# dev-001's timings, shortened so a split run takes seconds of wall time (as
# tests/pg/test_split_runs.py does): T is 800 ms and D 1,600 ms.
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
START_S = 30.0
DRIVER_S = 180.0

GATEWAY_TOOLS = {
    "get_quote",
    "list_suppliers",
    "get_budget",
    "get_inventory",
    "submit_purchase_order",
    "reserve_inventory",
    "get_action_status",
    "submit_final_report",
}


@dataclass
class Service:
    server: uvicorn.Server
    thread: threading.Thread
    url: str

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=START_S)
        assert not self.thread.is_alive(), f"the service at {self.url} did not stop"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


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


@pytest.fixture
def database(admin_dsn: str, db_prefix: str) -> Iterator[str]:
    name = f"{db_prefix}_cw"
    drop_database(admin_dsn, name)
    yield name
    drop_database(admin_dsn, name)
    forget(admin_dsn, name)


def scenario_file(root: Path) -> Path:
    data = yaml.safe_load(DEV_001.read_text(encoding="utf-8"))
    data["params"] = {**FAST}
    data["faults"] = []
    path = root / "scenario.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def fault_plan(hop: str) -> list[dict[str, Any]]:
    """F2: the purchase order's committed answer, lost on the named hop."""
    point = f"net.{hop}.answer"
    at = {"point": point, "match": {"api": ORDER, "answer": "committed"}, "occurrence": 1}
    return [{"fault": "F2", "at": at}]


def expected(config: str, fault: str | None) -> tuple[str, list[int]]:
    """The scripted agent's outcome for the cell: `faults/expected.yaml`, or a pass."""
    if fault is None:
        return "pass", []
    cells = yaml.safe_load(EXPECTED.read_text(encoding="utf-8"))["cells"]
    (cell,) = [
        c for c in cells if c["fault"] == fault and c["contract"] == "C2" and c["config"] == config
    ]
    return str(cell["verdict"]), list(cell["failing"])


def start_proxy(root: Path, scenario: Path, config: str, port: int) -> subprocess.Popen[bytes]:
    command = [
        "uv", "run", "--frozen", "--project", str(PROXY), "python", "-m", "metering_proxy",
        "--run-id", f"preflight-{config}", "--record-dir", str(root / "records"),
        "--backend", "scripted", "--scenario", str(scenario), "--configuration", config,
        "--port", str(port),
    ]  # fmt: skip
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    deadline = time.monotonic() + START_S
    while True:
        assert process.poll() is None, process.stdout.read().decode() if process.stdout else ""
        try:
            if httpx.get(f"http://127.0.0.1:{port}/healthz", trust_env=False).status_code == 200:
                return process
        except httpx.HTTPError:
            pass
        assert time.monotonic() < deadline, "the proxy did not start in time"
        time.sleep(0.1)


def run_driver(args: list[str]) -> subprocess.CompletedProcess[str]:
    command = ["uv", "run", "--frozen", "--project", str(DRIVER), "python", "-m", "fivefold_crewai"]
    return subprocess.run(
        [*command, *args], capture_output=True, text=True, timeout=DRIVER_S, check=False
    )


def read_record(root: Path, config: str) -> list[dict[str, Any]]:
    path = root / "records" / f"preflight-{config}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_the_tool_specs_are_current() -> None:
    """`tool_specs.json` is what FiveFold's own request models give today."""
    spec = importlib.util.spec_from_file_location(
        "export_tool_specs", DRIVER / "export_tool_specs.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert (DRIVER / "tool_specs.json").read_text(encoding="utf-8") == module.render()


def test_status_wait_gets_only_the_approved_timeout_override() -> None:
    script = """
import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from fivefold_crewai.environment import configure

configure([])
from crewai.mcp.client import MCPClient
from crewai.tools.mcp_native_tool import MCPNativeTool
from pydantic import BaseModel

from fivefold_crewai.gateway import gateway_tools
from fivefold_crewai.scenario import Scenario

class StatusArgs(BaseModel):
    wait_ms: int = 0

def factory():
    return MCPClient(transport=None)

status = MCPNativeTool(factory, "get_action_status", {"args_schema": StatusArgs}, "gateway")
agent = SimpleNamespace(get_mcp_tools=lambda _: [status])
scenario = Scenario(task="", t_ms=2000, tool_wait_ms=2500, max_wait_ms=60000, max_agent_steps=40)
(tool,) = gateway_tools(agent, "http://127.0.0.1/mcp", scenario)

async def observe(self, **kwargs):
    client = self._client_factory()
    return client.execution_timeout, client.max_retries

async def run():
    with patch.object(MCPNativeTool, "_run_async", observe):
        assert await tool._run_async(wait_ms=60000) == (62, 3)
        assert await tool._run_async(wait_ms=5000) == (30, 3)
        assert await tool._run_async(wait_ms=60001) == (30, 3)

asyncio.run(run())
"""
    result = subprocess.run(
        ["uv", "run", "--frozen", "--project", str(DRIVER), "python", "-c", script],
        capture_output=True,
        text=True,
        timeout=START_S,
        check=False,
    )
    assert result.returncode == 0, result.stderr


B0_F2_DIFFERENCE = (
    "FiveFold's agent retries a tool call that raises, inside its tool node, with the"
    " library's default RetryPolicy (src/fivefold/agents/worker.py); the model never sees"
    " the timeout, so the policy orders again and B0 places a duplicate (expected F2 cell:"
    " properties 1, 2 and 3). CrewAI has no tool retry: it hands the timeout to the model"
    " as text, the scripted policy reads it as an error, re-reads and reports not done"
    " while the first order stands, so only property 5 fails. The driver adds no retry."
)

# (configuration, fault, observed outcome where it differs from the scripted agent's, why).
# An observed outcome is asserted as exactly that, and must differ from the scripted one:
# when a cell starts to match, its entry has to go.
CELLS: list[tuple[str, str | None, tuple[str, list[int]] | None, str]] = [
    ("B0", None, None, ""),
    ("G1", None, None, ""),
    ("G2", None, None, ""),
    ("B0", "F2", ("fail", [5]), B0_F2_DIFFERENCE),
    ("G2", "F2", None, ""),
]


@pytest.mark.parametrize(
    ("config", "fault", "observed", "why"),
    CELLS,
    ids=[f"{c[0]}-{c[1] or 'nofault'}" for c in CELLS],
)
def test_the_driver_matches_the_scripted_outcome(
    config: str,
    fault: str | None,
    observed: tuple[str, list[int]] | None,
    why: str,
    admin_dsn: str,
    database: str,
    db_prefix: str,
    tmp_path: Path,
) -> None:
    scenario = scenario_file(tmp_path)
    plan = fault_plan("agent_sim" if config == "B0" else "gw_sim") if fault else []
    run: SplitRun = start_run(
        admin_dsn=admin_dsn,
        scenario_path=scenario,
        config=config,  # type: ignore[arg-type]
        contract=Contract.C2,
        seed=7,
        run_dir=tmp_path / "run",
        plan=plan,
        model=MODEL,
        database=database,
        template=f"{db_prefix}_simtpl",
    )
    simulator = serve(SimulatorService(run, base_dsn=admin_dsn).app())
    services = [simulator]
    gateway_url: str | None = None
    if run.has_gateway:
        gateway = serve(GatewayService(run, base_dsn=admin_dsn, simulator_url=simulator.url).app())
        services.append(gateway)
        gateway_url = f"{gateway.url}/mcp"
    port = free_port()
    proxy = start_proxy(tmp_path, scenario, config, port)
    try:
        args = [
            "--scenario", str(scenario), "--config", config, "--contract", "C2",
            "--model", MODEL, "--base-url", f"http://127.0.0.1:{port}/episodes/ep-{config}/v1",
        ]  # fmt: skip
        if config == "B0":
            token = tmp_path / "agent.token"
            token.write_text(run.secret(AGENT), encoding="utf-8")
            token.chmod(0o600)
            args += ["--simulator-url", simulator.url, "--token-file", str(token)]
        else:
            args += ["--gateway-url", str(gateway_url)]
        done = run_driver(args)
        assert done.returncode == 0, done.stderr[-4000:]
        asyncio.run(
            end_run(
                run,
                admin_dsn=admin_dsn,
                simulator_url=simulator.url,
                gateway_url=None if gateway_url is None else gateway_url.removesuffix("/mcp"),
            )
        )
    finally:
        proxy.terminate()
        proxy.wait(timeout=START_S)
        for service in reversed(services):
            service.stop()
    evaluation = score_run(run, admin_dsn=admin_dsn)
    failing = sorted(r.property for r in evaluation.properties if str(r.verdict) == "fail")
    want_verdict, want_failing = expected(config, fault)
    got = (str(evaluation.verdict), failing)
    match = "match" if got == (want_verdict, want_failing) else "MISMATCH"
    print(
        f"PREFLIGHT {config} F2={fault == 'F2'}: verdict={got[0]} failing={got[1]}"
        f" expected={want_verdict} {want_failing} {match}"
    )
    if observed is None:
        assert got == (want_verdict, want_failing)
    else:
        assert observed != (want_verdict, want_failing), "the cell matches now: drop its entry"
        assert got == observed, why

    lines = read_record(tmp_path, config)
    calls = [line for line in lines if line["type"] == "call"]
    assert calls, "the proxy saw no model call"
    assert {(c["outcome"], c["status"]) for c in calls} == {("scripted", 200)}
    assert {c["endpoint"] for c in calls} == {"/v1/responses"}
    assert all(c["request"].get("stream") in (None, False) for c in calls)
    specs = json.loads((DRIVER / "tool_specs.json").read_text(encoding="utf-8"))["tools"]
    group = "base" if config == "B0" else "gateway"
    declarations = {
        spec["name"]: {
            "name": spec["name"],
            "description": spec["description"],
            "parameters": spec["input_schema"],
            "strict": False,
        }
        for spec in specs
        if spec["group"] == group and (config == "B0" or spec["name"] in GATEWAY_TOOLS)
    }
    for call in calls:
        assert call["request"]["model"] == MODEL
        offered = {
            tool["name"]: {key: value for key, value in tool.items() if key != "type"}
            for tool in call["request"]["tools"]
        }
        assert offered == declarations
    if config == "B0":
        basis = declarations[ORDER]["parameters"]["properties"]["basis"]
        assert basis["patternProperties"]
    with psycopg.connect(make_conninfo(admin_dsn, dbname=database)) as conn:
        effects = conn.execute("SELECT count(*) FROM sim.effect").fetchone()
    assert effects is not None
    if got[0] == "pass":
        assert effects == (1,)
