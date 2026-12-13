"""Shared test fixtures.

Each test gets its own freshly seeded SQLite file under pytest's tmp_path, so
tests never touch the real crm.db and never see each other's writes.
"""
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app as crm


@pytest.fixture
def db_sessionmaker(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}",
                           connect_args={"check_same_thread": False})
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    # app.seed() and app.get_db() look these globals up at call time.
    monkeypatch.setattr(crm, "engine", engine)
    monkeypatch.setattr(crm, "SessionLocal", Session)
    crm.seed()
    yield Session
    engine.dispose()


@pytest.fixture
def client(db_sessionmaker):
    return TestClient(crm.app)


class _FrozenDatetime(datetime):
    """datetime whose now()/utcnow() return a fixed instant set by the test."""
    NOW: datetime = datetime(2026, 1, 1, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        if tz is None:  # same semantics as the real thing: naive machine-local time
            return cls.NOW.astimezone().replace(tzinfo=None)
        return cls.NOW.astimezone(tz)

    @classmethod
    def utcnow(cls):
        return cls.NOW.astimezone(timezone.utc).replace(tzinfo=None)


@pytest.fixture
def freeze_time(monkeypatch):
    """Call freeze_time(aware_datetime) to set what app.py sees as 'now'."""
    monkeypatch.setattr(crm, "datetime", _FrozenDatetime)

    def _set(instant: datetime):
        assert instant.tzinfo is not None, "freeze_time needs an aware datetime"
        _FrozenDatetime.NOW = instant

    return _set
