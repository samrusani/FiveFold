"""Switch CrewAI's own network and prompting features off, before `crewai` is imported.

Checked in crewai 1.15.45 and crewai-core (installed beside it):
- `crewai_core/telemetry.py`, `Telemetry._is_telemetry_disabled`: telemetry is off when
  any of `OTEL_SDK_DISABLED`, `CREWAI_DISABLE_TELEMETRY` or `CREWAI_DISABLE_TRACKING` is
  a yes-value. It is read when the telemetry singleton is built, so these go in first.
- `crewai/events/listeners/tracing/utils.py`, `should_enable_tracing`:
  `CREWAI_TRACING_ENABLED=false` is an explicit no. `Crew(tracing=False)` says the same
  per crew (the driver sets both).
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from urllib.parse import urlparse

OFF = {
    "OTEL_SDK_DISABLED": "true",
    "CREWAI_DISABLE_TELEMETRY": "true",
    "CREWAI_DISABLE_TRACKING": "true",
    "CREWAI_TRACING_ENABLED": "false",
}


def configure(urls: Iterable[str]) -> None:
    """Set the opt-outs, and keep the driver's own hosts off any proxy the shell names.

    The driver talks to the metering proxy, the gateway and the simulator, all local to
    the run. An `HTTP_PROXY` in the environment must not carry those calls elsewhere.
    """
    os.environ.update(OFF)
    hosts = sorted({h for h in (urlparse(url).hostname for url in urls) if h})
    existing = [os.environ.get("NO_PROXY", ""), os.environ.get("no_proxy", "")]
    value = ",".join(part for part in [*existing, *hosts] if part)
    os.environ["NO_PROXY"] = value
    os.environ["no_proxy"] = value
