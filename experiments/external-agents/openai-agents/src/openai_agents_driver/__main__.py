"""Command line: run one episode against a split run's services and the metering proxy.

    python -m openai_agents_driver --scenario PATH --config G2 --contract C2 \\
        --model-base-url http://proxy:8765/episodes/EP-1/v1 --model gpt-6.1-sol \\
        --gateway-url http://gateway:8000/mcp
    python -m openai_agents_driver --scenario PATH --config B0 --contract C2 \\
        --model-base-url http://proxy:8765/episodes/EP-1/v1 --model gpt-6.1-sol \\
        --simulator-url http://simulator:8100 --token-file agent-1.token

Exit status: 0 when the episode finished, 1 when it ended on the turn limit or the
arguments were refused.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from fivefold.domain.contracts import Contract
from fivefold.domain.scenario import load_scenario_file
from openai_agents_driver.driver import MAX_TURNS, run_episode


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m openai_agents_driver",
        description="Run one FiveFold episode through the OpenAI Agents SDK.",
    )
    parser.add_argument("--scenario", type=Path, required=True, help="the run's scenario file")
    parser.add_argument("--config", choices=["B0", "G1", "G2"], required=True)
    parser.add_argument("--contract", choices=[str(level) for level in Contract], required=True)
    parser.add_argument("--model", required=True, help="the model name sent to the proxy")
    parser.add_argument(
        "--model-base-url", required=True, help="the proxy's URL for this episode, ending /v1"
    )
    parser.add_argument("--gateway-url", help="the gateway's MCP endpoint (G1, G2)")
    parser.add_argument("--simulator-url", help="the simulator's service (B0)")
    parser.add_argument("--token-file", type=Path, help="the agent's credential (B0)")
    parser.add_argument("--reasoning-effort", help="send an explicit, shared reasoning effort")
    parser.add_argument("--max-turns", type=int, default=MAX_TURNS)
    args = parser.parse_args(argv)
    secret = None
    if args.token_file is not None:
        secret = args.token_file.read_text(encoding="utf-8").strip()
    try:
        episode = asyncio.run(
            run_episode(
                scenario=load_scenario_file(args.scenario),
                config=args.config,
                contract=Contract(args.contract),
                model=args.model,
                model_base_url=args.model_base_url,
                gateway_url=args.gateway_url,
                simulator_url=args.simulator_url,
                secret=secret,
                max_turns=args.max_turns,
                reasoning_effort=args.reasoning_effort,
            )
        )
    except ValueError as error:
        print(f"driver: {error}", file=sys.stderr)
        return 1
    print(f"openai-agents: {episode.ended} after {episode.model_calls} model calls")
    return 0 if episode.ended == "finished" else 1


if __name__ == "__main__":
    raise SystemExit(main())
