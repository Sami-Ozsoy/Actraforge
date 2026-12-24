"""Run the slice's Alembic migrations against PostgreSQL."""

from alembic import context
from sqlalchemy import Connection

from actraforge.infrastructure.db.engine import make_engine
from actraforge.infrastructure.db.models import Base


def _run_online(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


def _migrate() -> None:
    supplied: object = context.config.attributes.get("connection")
    if isinstance(supplied, Connection):
        _run_online(supplied)
        return

    engine = make_engine()
    try:
        if context.is_offline_mode():
            context.configure(url=engine.url, target_metadata=Base.metadata, literal_binds=True)
            with context.begin_transaction():
                context.run_migrations()
        else:
            with engine.connect() as connection:
                _run_online(connection)
    finally:
        engine.dispose()


_migrate()
