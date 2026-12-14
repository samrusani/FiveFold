# The OpenAI Agents SDK driver (record 0027, Part 1). Not built or run in the session that
# wrote it: there was no Docker daemon. Build from the repository root, because the driver
# depends on FiveFold by path:
#
#   docker build -f experiments/external-agents/openai-agents/Dockerfile -t fivefold-driver-openai-agents .
#
# Run it on the `fivefold-agent` network, with the proxy's episode URL and the gateway:
#
#   docker run --rm --network fivefold-agent fivefold-driver-openai-agents \
#       --scenario /app/scenarios/dev/dev-001-single-po.yaml --config G2 --contract C2 \
#       --model gpt-6.1-sol --model-base-url http://proxy:8765/episodes/EP-1/v1 \
#       --gateway-url http://gateway:8000/mcp
FROM python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b

RUN pip install --no-cache-dir uv==0.13.8 \
    && useradd --create-home --user-group --uid 10001 driver \
    && install -d -o driver -g driver /app

ENV UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    OPENAI_AGENTS_DISABLE_TRACING=1
USER driver
WORKDIR /app

# FiveFold, as the driver's path dependency (`../../..` from the driver's directory). Its
# build reads these files; the driver imports only the request models, the scenario loader
# and the contract levels.
COPY --chown=driver:driver pyproject.toml README.md LICENSE /fivefold/
COPY --chown=driver:driver src /fivefold/src
COPY --chown=driver:driver db /fivefold/db
COPY --chown=driver:driver scenarios/dev /fivefold/scenarios/dev
COPY --chown=driver:driver faults/expected.yaml faults/expected-f8.yaml /fivefold/faults/

# The locked set first, so a code change reuses the layer. The path in `[tool.uv.sources]` is
# relative to the project, so the project sits at /fivefold/experiments/external-agents/openai-agents.
COPY --chown=driver:driver experiments/external-agents/openai-agents/pyproject.toml experiments/external-agents/openai-agents/uv.lock /fivefold/experiments/external-agents/openai-agents/
COPY --chown=driver:driver experiments/external-agents/proxy /fivefold/experiments/external-agents/proxy
WORKDIR /fivefold/experiments/external-agents/openai-agents
RUN uv sync --frozen --no-dev --no-install-project

COPY --chown=driver:driver experiments/external-agents/openai-agents/src src
RUN uv sync --frozen --no-dev

ENTRYPOINT ["/app/.venv/bin/python", "-m", "openai_agents_driver"]
