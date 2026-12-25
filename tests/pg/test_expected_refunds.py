"""Replay the refund expected-outcome table with the deterministic harness (0028)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from typing import cast

import psycopg
import pytest

from fivefold.domain.scenario import load_scenario_file
from fivefold.harness.cells import Cell, cell_scenario, load_expected, refund_cell_plan
from fivefold.harness.run import Config, InprocRun, RunSpec
from fivefold.harness.temporal_worker import TemporalHost
from fivefold.paths import DEV_REFUNDS, EXPECTED_REFUNDS

pytestmark = pytest.mark.pg
EXPECTED = load_expected(EXPECTED_REFUNDS)


@pytest.fixture(scope="module")
def refund_temporal() -> Iterator[TemporalHost]:
    with TemporalHost() as host:
        yield host


def test_the_refund_matrix_has_the_required_contrasts_and_no_fault_controls() -> None:
    assert EXPECTED.scenario == load_scenario_file(DEV_REFUNDS).id
    assert EXPECTED.evaluated == (1, 2, 3, 4, 5)
    assert len({cell.name for cell in EXPECTED.cells}) == len(EXPECTED.cells)
    controls = {(cell.contract, cell.config) for cell in EXPECTED.cells if cell.fault == "none"}
    assert controls == {(cell.contract, cell.config) for cell in EXPECTED.cells}

    def comparison(cell: Cell) -> tuple[str, str | None, str]:
        # A copy from the agent reaches a different destination in B0.
        variant = "agent" if cell.variant in ("agent_sim", "agent_gw") else cell.variant
        return cell.fault, variant, str(cell.contract)

    passing = {
        comparison(cell)
        for cell in EXPECTED.cells
        if cell.config == "G2" and cell.verdict == "pass"
    }
    contrasts = {
        cell.fault
        for cell in EXPECTED.cells
        if cell.config == "B0" and cell.verdict == "fail" and comparison(cell) in passing
    }
    assert {"F2", "F3", "F4", "F5", "F6", "F7", "F9", "F11"} <= contrasts
    assert not any(cell.fault == "F8" for cell in EXPECTED.cells)


@pytest.mark.parametrize("cell", EXPECTED.cells, ids=lambda cell: cell.name)
def test_the_refund_cell_keeps_its_expected_outcome(
    run_database: Callable[[str], str],
    admin_dsn: str,
    request: pytest.FixtureRequest,
    cell: Cell,
) -> None:
    dsn = run_database(f"rf_{cell.name.lower().replace('-', '_')}")
    plan = refund_cell_plan(cell)
    scenario = cell_scenario(cell, load_scenario_file(DEV_REFUNDS))
    spec = RunSpec(scenario, cast(Config, cell.config), cell.contract, EXPECTED.seed, plan=plan)
    temporal = request.getfixturevalue("refund_temporal") if cell.config == "B1" else None
    run = InprocRun(spec, dsn, admin_dsn=admin_dsn, temporal_host=temporal)
    result = asyncio.run(run.execute())
    with psycopg.connect(dsn) as conn:
        fired = set(conn.execute("SELECT fault, variant, point FROM harness.fault_log"))
        conflicts = conn.execute(
            "SELECT idempotency_key FROM harness.message_log"
            " WHERE hop = 'gw_sim' AND kind = 'request' AND api = 'submit_refund'"
            " AND idempotency_key IS NOT NULL GROUP BY idempotency_key"
            " HAVING count(DISTINCT (sender, api, intent_id,"
            " body - ARRAY['approval_id', 'basis', 'client_ref', 'idempotency_key', 'intent_id']))"
            " > 1"
        ).fetchall()
        assert not conflicts, f"{cell.name} reused a gateway key with a different binding"
        if cell.fault == "none":
            assert conn.execute("SELECT effect_id, operation FROM sim.effect").fetchall() == [
                ("RF-0001", "submit_refund")
            ]
        if cell.fault == "F11" and cell.variant == "different_args":
            observed = conn.execute(
                "SELECT DISTINCT coalesce(body #>> '{params,arguments,amount_minor}',"
                " body ->> 'amount_minor')"
                " FROM harness.message_log WHERE sender = 'agent-1'"
                " AND kind = 'request' AND api = 'submit_refund'"
            ).fetchall()
            assert set(observed) == {("4500",), ("4499",)}

    for entry in plan:
        planned = (entry["fault"], entry.get("variant"), entry["at"]["point"])
        assert planned in fired, f"{cell.name} missed fault {planned}"
    evaluation = result.evaluation
    assert evaluation is not None
    assert tuple(evaluation.evaluated) == EXPECTED.evaluated
    failing = tuple(row.property for row in evaluation.properties if row.verdict == "fail")
    assert (str(evaluation.verdict), failing) == (cell.verdict, cell.failing), result.ends
