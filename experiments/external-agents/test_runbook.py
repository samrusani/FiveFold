"""Offline checks for the external evaluation's planning commands."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNBOOK = Path(__file__).with_name("runbook.py")
PRICES = ROOT / "prices/api-2026-11-29.yaml"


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
