"""Command line: run one episode against the metering proxy and a split run's services.

    python -m fivefold_crewai --scenario PATH --config G2 --contract C2 --model NAME \\
        --base-url http://HOST:PORT/episodes/EPISODE/v1 --gateway-url http://gateway:8000/mcp
    python -m fivefold_crewai --scenario PATH --config B0 --contract C2 --model NAME \\
        --base-url http://HOST:PORT/episodes/EPISODE/v1 \\
        --simulator-url http://127.0.0.1:8100 --token-file split-run/agent-1.token
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from fivefold_crewai.driver import Episode, run


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m fivefold_crewai", description=__doc__)
    parser.add_argument("--scenario", type=Path, required=True, help="the run's scenario file")
    parser.add_argument("--config", choices=["B0", "G1", "G2"], required=True)
    parser.add_argument("--contract", choices=["C0", "C1", "C2", "C3"], required=True)
    parser.add_argument("--model", required=True, help="the model name the proxy serves")
    parser.add_argument("--base-url", required=True, help="the proxy's base URL, with the episode")
    parser.add_argument("--api-key", default="sk-fivefold-no-key", help="ignored by the proxy")
    parser.add_argument("--gateway-url", help="the gateway's MCP endpoint (G1, G2)")
    parser.add_argument("--simulator-url", help="the simulator's service (B0)")
    parser.add_argument("--token-file", type=Path, help="the agent's credential (B0)")
    parser.add_argument("--reasoning-effort", help="sent as reasoning_effort, if given")
    args = parser.parse_args(argv)
    token = None
    if args.token_file is not None:
        token = args.token_file.read_text(encoding="utf-8").strip()
    episode = Episode(
        config=args.config,
        contract=args.contract,
        scenario=args.scenario,
        model=args.model,
        base_url=args.base_url,
        api_key=args.api_key,
        gateway_url=args.gateway_url,
        simulator_url=args.simulator_url,
        token=token,
        reasoning_effort=args.reasoning_effort,
    )
    try:
        summary = run(episode)
    except ValueError as error:
        print(f"driver: {error}", file=sys.stderr)
        return 1
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
