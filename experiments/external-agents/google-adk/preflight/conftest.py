"""Fixtures for the preflight: PostgreSQL, the run registry and the run template.

The preflight runs in FiveFold's own environment (`uv run --frozen pytest` at the repository
root) and starts the proxy and the driver as subprocesses in their own environments. The
database fixtures follow `tests/conftest.py`, with their own database prefix.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator

import psycopg
import pytest

from fivefold.harness.migrations import (
    DEFAULT_ADMIN_DSN,
    REGISTRY_ENV,
    TEMPLATE_ENV,
    bootstrap,
    drop_database,
    prepare_registry,
)
from fivefold.paths import DB_DIR

PREFIX = os.environ.get("FIVEFOLD_TEST_DB_PREFIX", "fivefold_adkpf")
if not re.fullmatch(r"[a-z_][a-z0-9_]{0,39}", PREFIX):
    raise ValueError("FIVEFOLD_TEST_DB_PREFIX must be at most 40 lowercase letters, digits or _")
REGISTRY = f"{PREFIX}_registry"
TEMPLATE = f"{PREFIX}_simtpl"


@pytest.fixture(scope="session")
def admin_dsn() -> Iterator[str]:
    """The admin connection string, with the component roles, a fresh registry and a fresh
    template in place for the session."""
    dsn = os.environ.get("FIVEFOLD_ADMIN_DSN", DEFAULT_ADMIN_DSN)
    with psycopg.connect(dsn, autocommit=True) as conn:
        bootstrap(conn, DB_DIR / "bootstrap.sql")
    drop_database(dsn, REGISTRY)
    drop_database(dsn, TEMPLATE)
    prepare_registry(dsn, DB_DIR / "registry", REGISTRY)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(REGISTRY_ENV, REGISTRY)
        patch.setenv(TEMPLATE_ENV, TEMPLATE)
        yield dsn
    drop_database(dsn, REGISTRY)
    drop_database(dsn, TEMPLATE)
