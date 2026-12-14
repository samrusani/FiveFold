"""Fixtures for the preflight: a PostgreSQL server and a run registry of its own.

The names carry a prefix of their own (`<FIVEFOLD_TEST_DB_PREFIX>_crewai`), so a preflight
never drops the databases of the core suite, which may run on the same server.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path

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

ROOT = Path(__file__).resolve().parents[4]
BASE_PREFIX = os.environ.get("FIVEFOLD_TEST_DB_PREFIX", "fivefold_test")
if not re.fullmatch(r"[a-z_][a-z0-9_]{0,39}", BASE_PREFIX):
    raise ValueError("FIVEFOLD_TEST_DB_PREFIX must be at most 40 lowercase letters, digits or _")
PREFIX = f"{BASE_PREFIX}_crewai"[:40]
REGISTRY = f"{PREFIX}_registry"
TEMPLATE = f"{PREFIX}_simtpl"


@pytest.fixture(scope="session")
def db_prefix() -> str:
    return PREFIX


@pytest.fixture(scope="session")
def admin_dsn() -> Iterator[str]:
    """The admin connection string, with the component roles and a fresh run registry in
    place, as `tests/conftest.py` of the core suite does."""
    dsn = os.environ.get("FIVEFOLD_ADMIN_DSN", DEFAULT_ADMIN_DSN)
    with psycopg.connect(dsn, autocommit=True) as conn:
        bootstrap(conn, ROOT / "db" / "bootstrap.sql")
    drop_database(dsn, REGISTRY)
    drop_database(dsn, TEMPLATE)
    prepare_registry(dsn, ROOT / "db" / "registry", REGISTRY)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(REGISTRY_ENV, REGISTRY)
        patch.setenv(TEMPLATE_ENV, TEMPLATE)
        yield dsn
    drop_database(dsn, REGISTRY)
    drop_database(dsn, TEMPLATE)
