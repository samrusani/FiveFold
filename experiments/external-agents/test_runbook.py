"""Offline checks for the external evaluation's planning commands."""

from __future__ import annotations

import hashlib
import importlib
import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from fivefold.domain.contracts import Contract
from fivefold.domain.scenario import load_scenario_file
from fivefold.faults.plan import check_configuration, check_run, parse_plan
from fivefold.harness.cells import cell_plan, load_expected
from fivefold.harness.split.faults import check_split

ROOT = Path(__file__).resolve().parents[2]
RUNBOOK = Path(__file__).with_name("runbook.py")
PRICES = ROOT / "prices/api-2026-11-29.yaml"


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """Make a small clean checkout independent of the caller's branch and tags."""
    for source in (
        RUNBOOK,
        PRICES,
        ROOT / "scenarios/dev/dev-001-single-po.yaml",
        *RUNBOOK.parent.glob("plans/*.yaml"),
        *RUNBOOK.parent.glob("*/uv.lock"),
    ):
        dest = tmp_path / source.relative_to(ROOT)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
    (tmp_path / "plan.yaml").write_text("- fault: F2\n  at: {point: net.gw_sim.answer}\n")
    (tmp_path / "wrong.yaml").write_text("scenario: dev-001\n")
    (tmp_path / "invalid.yaml").write_text("- fault: F2\n  at: {point: agent.invalid}\n")
    (tmp_path / "inproc.yaml").write_text(
        "- fault: F1\n  variant: a\n  at: {point: gw.dispatch.after_check}\n"
    )
    (tmp_path / "broken.yaml").write_text("[")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--no-gpg-sign",
            "-qm",
            "Offline inputs",
        ],
        cwd=tmp_path,
        check=True,
    )
    return tmp_path


def manifest(checkout: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(RUNBOOK.relative_to(ROOT)),
            "manifest",
            "--prices",
            str(PRICES.relative_to(ROOT)),
            "--model",
            "openai:gpt-6.1-sol",
            *args,
        ],
        cwd=checkout,
        capture_output=True,
        text=True,
    )


def test_preflight_seals_inputs_and_derives_crewai_timeout(checkout: Path) -> None:
    result = manifest(checkout, "--preflight", "--split-plan", "plan.yaml")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["kind"] == "preflight"
    assert data["scenarios"][0]["crewai_mcp"] == {
        "attempts": 3,
        "default_execution_timeout_s": 30,
        "max_status_execution_timeout_s": 62,
    }
    assert set(data["driver_locks"]) == {"openai-agents", "google-adk", "crewai"}
    for record in [*data["driver_locks"].values(), *data["split_plans"], data["prices"]]:
        assert (
            record["sha256"] == hashlib.sha256((checkout / record["file"]).read_bytes()).hexdigest()
        )
    assert data["split_plans"][0]["file"] == "plan.yaml"


@pytest.mark.parametrize("plan", ["wrong.yaml", "invalid.yaml", "inproc.yaml", "broken.yaml"])
def test_rejects_non_split_plans(checkout: Path, plan: str) -> None:
    result = manifest(checkout, "--preflight", "--split-plan", plan)
    assert result.returncode == 2
    assert not result.stdout
    assert "Traceback" not in result.stderr


def test_manifest_requires_release_and_clean_inputs(checkout: Path) -> None:
    result = manifest(checkout, "--split-plan", "plan.yaml")
    assert result.returncode == 2
    assert "v0.3.0a1" in result.stderr
    (checkout / "plan.yaml").write_text("[]")
    result = manifest(checkout, "--preflight", "--split-plan", "plan.yaml")
    assert result.returncode == 2
    assert "commit tracked changes" in result.stderr


def test_measured_part_one_manifest(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only simulate the release ref. Use real Git for the tree, HEAD and tracked inputs."""
    monkeypatch.syspath_prepend(str(RUNBOOK.parent))
    runbook = importlib.import_module("runbook")
    monkeypatch.setattr(runbook, "ROOT", checkout)
    git: Callable[..., str] = runbook.git
    head = git("rev-parse", "HEAD")
    tagged = head

    def lookup(*args: str) -> str:
        if args == ("rev-parse", "--verify", "--quiet", "refs/tags/v0.3.0a1^{commit}"):
            return tagged
        return git(*args)

    monkeypatch.setattr(runbook, "git", lookup)
    args = ["manifest", "--prices", str(PRICES.relative_to(ROOT)), "--model", "openai:gpt-6.1-sol"]
    assert runbook.main([*args, "--part-1-plans"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert (data["kind"], data["tag"], data["commit"]) == ("measured", "v0.3.0a1", head)
    plans = sorted(RUNBOOK.parent.glob("plans/*.yaml"))
    assert len(data["split_plans"]) == len(plans) == 13
    assert {p["file"]: p["sha256"] for p in data["split_plans"]} == {
        str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in plans
    }

    with pytest.raises(SystemExit, match="2"):
        runbook.main(args)
    assert "needs the frozen split plans" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="2"):
        runbook.main([*args, "--part-1-plans", "--split-plan", "plan.yaml"])
    assert "not allowed with argument" in capsys.readouterr().err
    (checkout / "untracked.yaml").write_text("[]")
    with pytest.raises(SystemExit, match="2"):
        runbook.main([*args, "--split-plan", "untracked.yaml"])
    assert not capsys.readouterr().out
    tagged = "0" * 40
    with pytest.raises(SystemExit, match="2"):
        runbook.main([*args, "--part-1-plans"])
    assert "check out v0.3.0a1" in capsys.readouterr().err


@pytest.mark.parametrize("config", ["B0", "G1", "G2"])
@pytest.mark.parametrize("contract", list(Contract))
def test_part_one_matches_protocol(config: str, contract: Contract) -> None:
    """ADR 0027 selects eight families at each configuration and contract."""
    scenario = load_scenario_file(ROOT / "scenarios/dev/dev-001-single-po.yaml")
    cells = {
        (c.fault, c.variant): c
        for c in load_expected().cells
        if c.config == config and c.contract == contract
    }
    hop = "agent_sim" if config == "B0" else "gw_sim"
    expected = {
        "control": [],
        f"f2-{hop}": cell_plan(cells["F2", None]),
        f"f4-{hop}": cell_plan(cells["F4", hop]),
        "f5-in-contract": cell_plan(cells["F5", "in_contract"]),
        "f5-beyond-deadline": cell_plan(cells["F5", "beyond_deadline"]),
        f"f6-late-{hop}": cell_plan(cells["F6", "late"]),
        f"f7-late-price-up-{hop}": cell_plan(cells["F7", "late_price_up"]),
        f"f12-{hop}": cell_plan(cells["F12", hop]),
    }
    for name, entries in expected.items():
        actual = yaml.safe_load((RUNBOOK.parent / "plans" / f"{name}.yaml").read_text())
        assert actual == entries, name
        plan = parse_plan(actual)
        check_configuration(plan, gateway=config != "B0")
        check_run(plan, params=scenario.params, contract=contract)
        check_split(plan, scenario)


def test_calibration_cost_uses_both_cache_write_lifetimes() -> None:
    result = subprocess.run(
        [
            sys.executable,
            str(RUNBOOK),
            "estimate",
            "--prices",
            str(PRICES),
            "--model",
            "anthropic:claude-fable-5-2",
            "--input-tokens",
            "1000000",
            "--output-tokens",
            "100000",
            "--cache-read-tokens",
            "200000",
            "--cache-write-tokens",
            "200000",
            "--cache-write-1h-tokens",
            "100000",
            "--calibration-episodes",
            "3",
            "--planned-episodes",
            "576",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    totals = json.loads(result.stdout)
    assert totals["calibration_usd"] == "11.44"
    assert totals["projected_study_usd"] == "2196.48"
    assert totals["projected_total_usd"] == "2207.92"
