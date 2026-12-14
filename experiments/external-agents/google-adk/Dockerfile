# The Google ADK driver's image (record 0027, Part 1). Not built or run in this sprint: there
# is no Docker daemon in the build environment.
#
# Build from this directory:
#   docker build -t fivefold-adk-driver .
# Run (G2) on the agent network, with the proxy on the same network:
#   docker run --rm --network fivefold-agent -v "$PWD/spec.json:/spec.json:ro" fivefold-adk-driver \
#     --config G2 --spec /spec.json --model gpt-6.1-sol --proxy-url http://proxy:8765 \
#     --episode EP-1 --gateway-url http://gateway:8000/mcp
FROM python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b

# The same uv as CI.
RUN pip install --no-cache-dir uv==0.13.8 \
    && useradd --create-home --uid 10001 driver

WORKDIR /app
USER driver
ENV UV_PROJECT_ENVIRONMENT=/home/driver/venv \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    LITELLM_LOCAL_MODEL_COST_MAP=True \
    LITELLM_LOCAL_BLOG_POSTS=True \
    LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS=True \
    OTEL_SDK_DISABLED=true

# The locked dependencies first, so a source change does not reinstall them. The lock holds
# hashes, and --locked refuses a lock that does not match pyproject.toml.
COPY --chown=driver:driver pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY --chown=driver:driver src ./src
RUN uv sync --locked --no-dev

# The driver holds no provider key and no simulator credential in G1 and G2. In B0 the
# agent's token is mounted as a file and named with --token-file.
ENTRYPOINT ["/home/driver/venv/bin/python", "-m", "fivefold_adk_driver"]
