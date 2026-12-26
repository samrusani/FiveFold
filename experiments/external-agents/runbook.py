"""Generate offline run inputs for record 0027. Neither command calls a model."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from collections.abc import Sequence
from decimal import Decimal
from math import ceil
from pathlib import Path

import yaml

from fivefold.domain.prices import load_price_file
from fivefold.domain.scenario import load_scenario_file, scenario_digest
from fivefold.faults.plan import parse_plan
from fivefold.harness.split.faults import check_split

ROOT = Path(__file__).resolve().parents[2]
TAG = "v0.3.0a1"
DRIVERS = ("openai-agents", "google-adk", "crewai")
MCP_PIN = "c799c8552b0f27b7a33a7b9233773da144dddcf5"
DEFAULT_SCENARIO = Path("scenarios/dev/dev-001-single-po.yaml")
# ADR 0027. List the required files explicitly so a missing family fails the freeze.
PART_ONE_PLANS = (
    "control",
    "f5-in-contract",
    "f5-beyond-deadline",
    *(
        f"{family}-{hop}"
        for family in ("f2", "f4", "f6-late", "f7-late-price-up", "f12")
        for hop in ("agent_sim", "gw_sim")
    ),
)


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def repository_file(path: Path) -> Path:
    relative = (ROOT / path).resolve().relative_to(ROOT)
    git("ls-files", "--error-unmatch", "--", relative.as_posix())
    return relative


def file_digest(path: Path) -> dict[str, str]:
    path = repository_file(path)
    with (ROOT / path).open("rb") as file:
        sha256 = hashlib.file_digest(file, "sha256").hexdigest()
    return {"file": path.as_posix(), "sha256": sha256}


def model_id(text: str) -> tuple[str, str]:
    provider, separator, model = text.partition(":")
    if not separator or not provider or not model:
        raise argparse.ArgumentTypeError("use PROVIDER:MODEL")
    return provider, model


def manifest(args: argparse.Namespace) -> dict[str, object]:
    if git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError("commit tracked changes before making a manifest")
    commit = git("rev-parse", "HEAD")
    if not args.preflight:
        try:
            tagged = git("rev-parse", "--verify", "--quiet", f"refs/tags/{TAG}^{{commit}}")
        except subprocess.CalledProcessError:
            raise ValueError(f"fetch and check out {TAG} to make a measured-run manifest") from None
        if tagged != commit:
            raise ValueError(f"check out {TAG} before making a measured-run manifest")
        if not args.split_plan:
            raise ValueError("a measured-run manifest needs the frozen split plans")
    prices = file_digest(args.prices)
    price_file = load_price_file(ROOT / prices["file"])
    models = []
    for provider, model in args.model:
        price_file.price(provider, model)
        models.append({"provider": provider, "model": model})
    plans = []
    for path in args.split_plan:
        path = repository_file(path)
        try:
            entries = yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))
        except yaml.YAMLError:
            raise ValueError(f"{path} is not valid YAML") from None
        if not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
            raise ValueError(f"{path} must hold a list of fault entries")
        plans.append((path, parse_plan(entries)))
    scenarios = []
    for path in args.scenario or [DEFAULT_SCENARIO]:
        path = repository_file(path)
        scenario = load_scenario_file(ROOT / path)
        for _, plan in plans:
            check_split(plan, scenario)
        scenarios.append(
            {
                "file": path.as_posix(),
                "id": scenario.id,
                "scenario_digest": scenario_digest(scenario),
                "crewai_mcp": {
                    "attempts": 3,
                    "default_execution_timeout_s": 30,
                    "max_status_execution_timeout_s": max(
                        30,
                        ceil(
                            (scenario.params.max_wait_ms + scenario.params.dispatch_timeout_ms)
                            / 1000
                        ),
                    ),
                },
            }
        )
    return {
        "schema": 1,
        "kind": "preflight" if args.preflight else "measured",
        "tag": TAG,
        "commit": commit,
        "scenarios": scenarios,
        "split_plans": [file_digest(path) for path, _ in plans],
        "driver_locks": {
            driver: file_digest(Path("experiments/external-agents") / driver / "uv.lock")
            for driver in DRIVERS
        },
        "model_ids": models,
        "server_commits": {"filesystem": MCP_PIN, "memory": MCP_PIN},
        "prices": {**prices, "price_date": str(price_file.price_date)},
    }


def estimate(args: argparse.Namespace) -> dict[str, str | int]:
    if args.calibration_episodes < 1 or args.planned_episodes < 0:
        raise ValueError("provide a positive calibration count and a nonnegative planned count")
    price = load_price_file(args.prices).price(*args.model)
    if price.cache_rates_missing(args.cache_read_tokens, args.cache_write_tokens):
        raise ValueError("the price file does not cover the reported cache token counts")
    spent = price.cache_adjusted_cost_usd(
        args.input_tokens,
        args.output_tokens,
        args.cache_read_tokens,
        args.cache_write_tokens,
        args.cache_write_1h_tokens,
    )
    average = spent / Decimal(args.calibration_episodes)
    projected = spent * args.planned_episodes / Decimal(args.calibration_episodes)
    return {
        "calibration_usd": str(spent),
        "calibration_episodes": args.calibration_episodes,
        "planned_episodes": args.planned_episodes,
        "mean_calibration_usd": str(average),
        "projected_study_usd": str(projected),
        "projected_total_usd": str(spent + projected),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("manifest", help="hash the tracked inputs")
    make.add_argument("--prices", type=Path, required=True)
    make.add_argument("--model", type=model_id, action="append", required=True)
    make.add_argument("--scenario", type=Path, action="append")
    plans = make.add_mutually_exclusive_group()
    plans.add_argument("--split-plan", type=Path, action="append", default=[])
    plans.add_argument(
        "--part-1-plans", action="store_true", help="freeze the complete ADR 0027 Part 1 plan set"
    )
    make.add_argument("--preflight", action="store_true", help="allow an untagged checkout")
    cost = commands.add_parser("estimate", help="project spend from measured token counts")
    cost.add_argument("--prices", type=Path, required=True)
    cost.add_argument("--model", type=model_id, required=True)
    cost.add_argument("--input-tokens", type=int, required=True)
    cost.add_argument("--output-tokens", type=int, required=True)
    cost.add_argument("--cache-read-tokens", type=int, default=0)
    cost.add_argument("--cache-write-tokens", type=int, default=0)
    cost.add_argument("--cache-write-1h-tokens", type=int, default=0)
    cost.add_argument("--calibration-episodes", type=int, required=True)
    cost.add_argument("--planned-episodes", type=int, required=True)
    args = parser.parse_args(argv)
    if args.command == "manifest" and args.part_1_plans:
        folder = Path("experiments/external-agents/plans")
        args.split_plan = [folder / f"{name}.yaml" for name in PART_ONE_PLANS]
    try:
        output = manifest(args) if args.command == "manifest" else estimate(args)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        parser.error(str(error))
    print(json.dumps(output, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
