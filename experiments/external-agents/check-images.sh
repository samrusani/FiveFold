#!/usr/bin/env bash
# From the repository root. Builds use the locked dependencies. Containers run offline.
set -euo pipefail

drivers=experiments/external-agents
for driver in openai-agents google-adk crewai; do
    context="$drivers/$driver"
    if [[ "$driver" == openai-agents ]]; then
        context=.  # FiveFold is a path dependency.
    fi
    echo "Checking $driver"
    image=$(docker build --quiet -f "$drivers/$driver/Dockerfile" "$context")
    docker run --rm --network none "$image" --help
    if [[ "$driver" == openai-agents ]]; then
        docker run --rm -i --network none --entrypoint /app/.venv/bin/python "$image" - <<'PY'
from pathlib import Path

import yaml

from fivefold.domain.scenario import load_scenario_file
from fivefold.paths import EXPECTED_REFUNDS

scenario = load_scenario_file(Path("/fivefold/scenarios/dev/dev-001-single-po.yaml"))
assert scenario.id == "dev-001-single-po"
assert yaml.safe_load(EXPECTED_REFUNDS.read_bytes())["scenario"] == "dev-002-refunds"
PY
    fi
done
