"""Create PostgreSQL sessions with the slice's transaction isolation."""

import os

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

DSN_ENV = "ACTRAFORGE_DSN"


def make_engine(dsn: str | None = None, *, options: str | None = None) -> Engine:
    """Open a READ COMMITTED engine using the configured psycopg DSN."""
    url = make_url(os.environ[DSN_ENV] if dsn is None else dsn)
    if url.drivername in ("postgres", "postgresql"):
        url = url.set(drivername="postgresql+psycopg")
    if url.drivername != "postgresql+psycopg":
        raise ValueError("The database DSN must use PostgreSQL with psycopg")
    if options is not None:
        existing = url.normalized_query.get("options", ())
        url = url.update_query_dict({"options": " ".join((*existing, options))})
    return create_engine(url, isolation_level="READ COMMITTED", pool_pre_ping=True)


def make_session_factory(engine: Engine | None = None) -> sessionmaker[Session]:
    """Create a session factory, reading the DSN when no engine is supplied."""
    return sessionmaker(make_engine() if engine is None else engine)
