"""PostgreSQL fixtures for the preflight: the roles, a run registry and a template database
of this project's own, so a preflight never touches another test run's databases.

Set FIVEFOLD_ADMIN_DSN to a PostgreSQL 16 server, connecting as a superuser, for example
`postgresql://postgres@127.0.0.1:5442/postgres`. Every database starts with
FIVEFOLD_TEST_DB_PREFIX (default `ff_oaa`).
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

PREFIX = os.environ.get("FIVEFOLD_TEST_DB_PREFIX", "ff_oaa")
if not re.fullmatch(r"[a-z_][a-z0-9_]{0,39}", PREFIX):
    raise ValueError("FIVEFOLD_TEST_DB_PREFIX must be at most 40 lowercase letters, digits or _")


@pytest.fixture(scope="session")
def db_prefix() -> str:
    return PREFIX


@pytest.fixture(scope="session")
def admin_dsn() -> Iterator[str]:
    """The admin DSN, with the component roles and a fresh registry and template in place."""
    dsn = os.environ.get("FIVEFOLD_ADMIN_DSN", DEFAULT_ADMIN_DSN)
    registry, template = f"{PREFIX}_registry", f"{PREFIX}_simtpl"
    with psycopg.connect(dsn, autocommit=True) as conn:
        bootstrap(conn, DB_DIR / "bootstrap.sql")
    drop_database(dsn, registry)
    drop_database(dsn, template)
    prepare_registry(dsn, DB_DIR / "registry", registry)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(REGISTRY_ENV, registry)
        patch.setenv(TEMPLATE_ENV, template)
        yield dsn
    drop_database(dsn, registry)
    drop_database(dsn, template)
