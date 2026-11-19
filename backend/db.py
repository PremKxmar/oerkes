"""SQLAlchemy engines and sessions, one engine per database URL.

PostgreSQL is the target database (psycopg 3 driver). SQLite URLs also work,
which keeps a quick unit-test path, but every integration and end-to-end test
in this repo runs against PostgreSQL (see tests/conftest.py).
"""
from __future__ import annotations

from contextlib import contextmanager
from functools import lru_cache
from typing import Iterator

import sqlalchemy

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker


def normalize_url(url: str) -> str:
    if not url:
        raise RuntimeError("Database URL is empty. Set it in .env (see .env.example) or run scripts/local_postgres.py.")
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


_ENGINES: dict[str, Engine] = {}


def engine_for(url: str) -> Engine:
    url = normalize_url(url)
    if url in _ENGINES:
        return _ENGINES[url]
    if url.startswith("sqlite"):
        eng = create_engine(url, connect_args={"check_same_thread": False})

        @event.listens_for(eng, "connect")
        def _fk_on(dbapi_conn, _):  # SQLite needs FKs switched on per connection
            dbapi_conn.execute("PRAGMA foreign_keys=ON")
    else:
        eng = create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=10)
    _ENGINES[url] = eng
    return eng


@lru_cache(maxsize=None)
def _factory(url: str) -> sessionmaker:
    return sessionmaker(bind=engine_for(url), expire_on_commit=False, future=True)


@contextmanager
def session_scope(url: str) -> Iterator[Session]:
    """Transaction per block: commit on success, roll back on any error."""
    s = _factory(url)()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def dispose_all() -> None:
    for eng in _ENGINES.values():
        eng.dispose()
    _ENGINES.clear()
    _factory.cache_clear()
