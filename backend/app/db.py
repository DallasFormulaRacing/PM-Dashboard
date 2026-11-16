from datetime import UTC, datetime
from functools import lru_cache

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    pass


def utcnow() -> datetime:
    return datetime.now(UTC)


def make_session_factory(engine: Engine) -> sessionmaker:
    # expire_on_commit=False: the worker commits between claim, send and record,
    # and keeps reading the same objects across those commits.
    return sessionmaker(bind=engine, expire_on_commit=False)


@lru_cache
def get_engine() -> Engine:
    return create_engine(get_settings().sync_database_url, pool_pre_ping=True)


@lru_cache
def get_session_factory() -> sessionmaker:
    return make_session_factory(get_engine())


# Async engine for the API endpoints. Same database, asyncpg driver. The sync engine above stays
# for the Celery worker, the CLI and alembic.
@lru_cache
def get_async_engine() -> AsyncEngine:
    return create_async_engine(get_settings().async_database_url, pool_pre_ping=True)


def make_async_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    # expire_on_commit=False: after commit, objects keep their values. In async code a lazy reload of an
    # expired attribute would fail (there's no implicit await), so we never expire.
    return async_sessionmaker(bind=engine, expire_on_commit=False)


@lru_cache
def get_async_session_factory() -> async_sessionmaker[AsyncSession]:
    return make_async_session_factory(get_async_engine())
