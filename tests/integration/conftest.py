"""Opt-in PostgreSQL integration tests in an isolated schema."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import Connection, Engine
from sqlalchemy.schema import CreateSchema, DropSchema

from actraforge.infrastructure.db import DSN_ENV, make_engine

_INTEGRATION_DIR = Path(__file__).resolve().parent


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark all integration tests and skip them unless explicitly enabled."""
    enabled = os.environ.get("ACTRAFORGE_INTEGRATION") == "1"
    for item in items:
        if item.path.is_relative_to(_INTEGRATION_DIR):
            item.add_marker(pytest.mark.integration)
            if not enabled and item.path.name != "test_compose_smoke.py":
                item.add_marker(pytest.mark.skip(reason="Set ACTRAFORGE_INTEGRATION=1"))


@pytest.fixture(scope="session")
def db_engine() -> Iterator[Engine]:
    """Migrate one disposable schema for the repository integration tests."""
    with _schema() as engine:
        yield engine


@pytest.fixture
def isolated_db_engine() -> Iterator[Engine]:
    """Give each runtime integration test its own migrated schema."""
    with _schema() as engine:
        yield engine


@contextmanager
def _schema() -> Iterator[Engine]:
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import event

    if DSN_ENV not in os.environ:
        pytest.fail(f"Set {DSN_ENV} to the PostgreSQL integration test DSN")
    schema = f"actraforge_test_{uuid4().hex}"
    admin_engine = make_engine()
    options = f"-csearch_path={schema}"
    integration_dsn = admin_engine.url.update_query_dict({"options": options})
    engine = make_engine(integration_dsn.render_as_string(hide_password=False))

    @event.listens_for(engine, "engine_connect")
    def _check_schema(connection: Connection) -> None:
        # The fixture always isolates migrations and repository statements.
        assert connection.exec_driver_sql("SELECT current_schema()").scalar_one() == schema
        connection.rollback()

    try:
        with admin_engine.begin() as connection:
            connection.execute(CreateSchema(schema))
        try:
            config = Config(_INTEGRATION_DIR.parents[1] / "alembic.ini")
            with engine.begin() as connection:
                config.attributes["connection"] = connection
                command.upgrade(config, "head")
            yield engine
        finally:
            engine.dispose()
            with admin_engine.begin() as connection:
                connection.execute(DropSchema(schema, cascade=True))
    finally:
        admin_engine.dispose()
