"""The command line: `python -m fivefold_adk_driver`. See README.md."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from fivefold_adk_driver.agent import (
    Config,
    Settings,
    apply_quiet_environment,
    run_episode,
    write_log,
)
from fivefold_adk_driver.spec import load_spec


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fivefold_adk_driver",
        description="Run one episode of the procurement task through Google ADK.",
    )
    parser.add_argument("--config", choices=["B0", "G1", "G2"], required=True)
    parser.add_argument(
        "--spec", type=Path, required=True, help="the episode spec (scripts/make_spec.py)"
    )
    parser.add_argument(
        "--model", required=True, help="the model name the proxy gets, such as gpt-6.1-sol"
    )
    parser.add_argument("--proxy-url", required=True, help="the metering proxy, http://HOST:PORT")
    parser.add_argument("--episode", required=True, help="the episode id, one per episode")
    parser.add_argument("--api-key", default="dummy", help="ignored by the proxy")
    parser.add_argument("--gateway-url", help="the gateway's MCP endpoint (G1, G2)")
    parser.add_argument("--simulator-url", help="the simulator's service (B0)")
    parser.add_argument("--token-file", type=Path, help="the agent's token (B0)")
    parser.add_argument("--reasoning-effort", help="passed to the model as reasoning_effort")
    parser.add_argument(
        "--b0-attempts", type=int, default=3, help="attempts per B0 call on a transport failure"
    )
    parser.add_argument(
        "--native-mcp", action="store_true",
        help="keep ADK's fencing of MCP tool descriptions and its MCP result envelope",
    )  # fmt: skip
    parser.add_argument("--log", type=Path, help="write the episode's events here, as JSON")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    apply_quiet_environment()
    token = args.token_file.read_text(encoding="utf-8").strip() if args.token_file else None
    config: Config = args.config
    settings = Settings(
        config=config,
        spec=load_spec(args.spec),
        model=args.model,
        base_url=f"{args.proxy_url.rstrip('/')}/episodes/{args.episode}/v1",
        api_key=args.api_key,
        gateway_url=args.gateway_url,
        simulator_url=args.simulator_url,
        token=token,
        reasoning_effort=args.reasoning_effort,
        b0_attempts=args.b0_attempts,
        native_mcp=args.native_mcp,
    )
    try:
        outcome = asyncio.run(run_episode(settings))
    except ValueError as error:
        print(f"driver: {error}", file=sys.stderr)
        return 1
    if args.log is not None:
        write_log(args.log, outcome)
    print(
        f"adk: {outcome.llm_calls} model calls, {len(outcome.tool_calls)} tool calls, "
        f"final {outcome.final_text!r}" + (f", error {outcome.error}" if outcome.error else "")
    )
    return 0 if outcome.error is None and outcome.final_text else 1


if __name__ == "__main__":
    raise SystemExit(main())
