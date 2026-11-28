# The CrewAI driver image (record 0027, Part 1). Build with this directory as the context:
#
#   docker build -t fivefold-driver-crewai experiments/external-agents/crewai
#
# The image holds the driver and the full locked set of its dependencies, and no FiveFold
# package. It needs the scenario file, which `docker run` mounts. Not built in the
# environment that wrote it (no Docker daemon there): the first build is its first test.
FROM python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b

RUN pip install --no-cache-dir uv==0.13.8 \
    && useradd --create-home --user-group --uid 10001 driver

USER driver
WORKDIR /app
ENV UV_PROJECT_ENVIRONMENT=/home/driver/venv \
    PATH=/home/driver/venv/bin:$PATH

COPY --chown=driver:driver pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project

COPY --chown=driver:driver tool_specs.json ./
COPY --chown=driver:driver src ./src
RUN uv sync --locked

# CrewAI's own telemetry and tracing are switched off by the driver at start
# (src/fivefold_crewai/environment.py), whatever the container's environment says.
ENTRYPOINT ["python", "-m", "fivefold_crewai"]
