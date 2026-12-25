"""Offline checks for the external evaluation's planning commands."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RUNBOOK = Path(__file__).with_name("runbook.py")
PRICES = ROOT / "prices/api-2026-11-29.yaml"


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """Make a small clean checkout independent of the caller's branch and tags."""
    for source in (RUNBOOK, PRICES, ROOT / "scenarios/dev/dev-001-single-po.yaml"):
        dest = tmp_path / source.relative_to(ROOT)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
    for driver in ("openai-agents", "google-adk", "crewai"):
        folder = tmp_path / "experiments/external-agents" / driver
        folder.mkdir()
        (folder / "uv.lock").write_text(driver)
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
