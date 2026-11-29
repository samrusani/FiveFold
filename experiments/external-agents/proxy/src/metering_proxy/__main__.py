"""The command line: `python -m metering_proxy`. See README.md."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from fivefold.agents.policy import Mode
from fivefold.domain.scenario import ScenarioError, load_scenario_file
from metering_proxy.app import ConfigError, ProxyConfig, ScriptedConfig, Upstream, create_app
from metering_proxy.budget import BudgetError, load_budget
from metering_proxy.scripted_backend import ScriptedBackend


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m metering_proxy",
        description="A recording and metering proxy: one OpenAI-compatible service per run.",
    )
    parser.add_argument("--run-id", required=True, help="names the record file <run-id>.jsonl")
    parser.add_argument("--record-dir", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--backend", choices=["provider", "local", "scripted"], required=True)
    parser.add_argument(
        "--upstream-url", help="the upstream base URL, such as https://api.openai.com/v1"
    )
    parser.add_argument(
        "--api-key-env", help="the environment variable that holds the upstream key"
    )
    parser.add_argument("--timeout-s", type=float, default=600.0)
    parser.add_argument(
        "--budget", type=Path, help="the budget file (required for --backend provider)"
    )
    parser.add_argument("--scenario", type=Path, help="scripted: the scenario file")
    parser.add_argument(
        "--configuration", choices=["B0", "G1", "G2"], help="scripted: the configuration"
    )
    parser.add_argument("--rank", type=int, default=0, help="scripted: the worker's option rank")
    return parser


def build_config(args: argparse.Namespace, environ: dict[str, str]) -> ProxyConfig:
    """The run configuration for parsed arguments. Raises `ConfigError`."""
    try:
        budget = load_budget(args.budget) if args.budget else None
    except BudgetError as error:
        raise ConfigError(str(error)) from None
    if args.backend == "scripted":
        if args.scenario is None or args.configuration is None:
            raise ConfigError("--backend scripted needs --scenario and --configuration")
        if args.upstream_url or args.api_key_env:
            raise ConfigError(
                "--backend scripted forwards nothing: drop --upstream-url and --api-key-env"
            )
        try:
            scenario = load_scenario_file(args.scenario)
        except (OSError, ScenarioError) as error:
            raise ConfigError(f"cannot load the scenario: {error}") from None
        mode = Mode.BASELINE if args.configuration == "B0" else Mode.GATEWAY
        backend: Upstream | ScriptedConfig = ScriptedConfig(
            ScriptedBackend(scenario, mode, args.rank), str(args.scenario), args.configuration
        )
    else:
        if not args.upstream_url:
            raise ConfigError(f"--backend {args.backend} needs --upstream-url")
        if args.scenario is not None or args.configuration is not None:
            raise ConfigError("--scenario and --configuration are for --backend scripted only")
        key = None
        if args.api_key_env:
            key = environ.get(args.api_key_env)
            if not key:
                raise ConfigError(f"the environment variable {args.api_key_env} is not set")
        elif args.backend == "provider":
            raise ConfigError("--backend provider needs --api-key-env")
        backend = Upstream(args.backend, args.upstream_url, key, args.timeout_s)
    return ProxyConfig(args.run_id, args.record_dir, backend, budget)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        app = create_app(build_config(args, dict(os.environ)))
    except (ConfigError, FileExistsError) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
