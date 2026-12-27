"""``make_engine`` and ``session_scope`` (the table-free engine/session helpers)."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any, Iterator

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from shared.core import db as core_db
from shared.core.db import make_engine, session_scope

pytestmark = pytest.mark.unit


def _pragma(engine, name: str):  # type: ignore[no-untyped-def]
    with engine.connect() as conn:
        return conn.execute(text(f"PRAGMA {name}")).scalar()


def test_sqlite_engine_enables_wal_busy_timeout_and_foreign_keys(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'a.db'}")
    try:
        assert _pragma(engine, "journal_mode") == "wal"
        assert _pragma(engine, "busy_timeout") == 30_000
        assert _pragma(engine, "foreign_keys") == 1
    finally:
        engine.dispose()


def test_engine_is_usable_from_another_thread(tmp_path: Path) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'b.db'}")
    errors: list[BaseException] = []

    def work() -> None:
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)

    thread = threading.Thread(target=work)
    thread.start()
    thread.join()
    engine.dispose()
    assert not errors


class _FakeSession:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def rollback(self) -> None:
        self.calls.append("rollback")

    def close(self) -> None:
        self.calls.append("close")


def test_session_scope_closes_without_rollback_on_success() -> None:
    session = _FakeSession()
    with session_scope(lambda: session) as got:
        assert got is session
    assert session.calls == ["close"]


def test_session_scope_rolls_back_then_closes_and_propagates() -> None:
    session = _FakeSession()
    with pytest.raises(ValueError, match="boom"):
        with session_scope(lambda: session):
            raise ValueError("boom")
    assert session.calls == ["rollback", "close"]


@pytest.fixture
def slow_write_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """A file database with one table, where a write is slow from 0.1 s."""
    monkeypatch.setattr(core_db, "_SLOW_WRITE_WARN_S", 0.1)
    engine = make_engine(f"sqlite:///{tmp_path / 'slow.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE t (x INTEGER)"))
    yield engine
    engine.dispose()


def _slow_writes(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "shared.core.db" and "Slow database write" in r.message]


@pytest.mark.parametrize("end", ["commit", "rollback", "close"])
def test_a_write_left_open_too_long_is_logged_with_its_first_statement(
    slow_write_engine: Any, caplog: pytest.LogCaptureFixture, end: str
) -> None:
    with slow_write_engine.connect() as conn:
        conn.execute(text("INSERT INTO t\n  VALUES (1)"))
        time.sleep(0.15)
        conn.execute(text("UPDATE t SET x = 2"))
        if end != "close":
            getattr(conn, end)()
    (record,) = _slow_writes(caplog)
    assert record.levelno == logging.WARNING
    assert "Started by: INSERT INTO t VALUES (1)" in record.message
    first_statement_s, held_s = record.args[1], record.args[2]  # type: ignore[index]
    assert first_statement_s < 0.1 <= held_s  # type: ignore[operator]


def test_slow_work_before_a_quick_write_is_not_logged(
    slow_write_engine: Any, caplog: pytest.LogCaptureFixture
) -> None:
    with slow_write_engine.connect() as conn:
        conn.execute(text("SELECT * FROM t")).all()
        time.sleep(0.15)
        conn.execute(text("INSERT INTO t VALUES (1)"))
        conn.commit()
        time.sleep(0.15)  # the timer must stop at the commit, not at the next use of the connection
        conn.execute(text("INSERT INTO t VALUES (2)"))
        conn.commit()
    assert _slow_writes(caplog) == []


def test_waiting_for_another_writer_is_not_reported_as_holding_the_lock(
    slow_write_engine: Any, caplog: pytest.LogCaptureFixture
) -> None:
    locked = threading.Event()

    def hold() -> None:
        with slow_write_engine.connect() as conn:
            conn.execute(text("INSERT INTO t VALUES (1)"))
            locked.set()
            time.sleep(0.4)
            conn.commit()

    holder = threading.Thread(target=hold)
    holder.start()
    assert locked.wait(5)
    with slow_write_engine.connect() as conn:
        conn.execute(text("DELETE FROM t"))
        conn.commit()
    holder.join()
    by_statement = {str(r.args[3]): r.args for r in _slow_writes(caplog)}  # type: ignore[index]
    _total, first_statement_s, held_s, _sql = by_statement["DELETE FROM t"]  # type: ignore[misc]
    assert first_statement_s >= 0.1 > held_s  # type: ignore[operator]
    assert by_statement["INSERT INTO t VALUES (1)"][2] >= 0.1  # type: ignore[index, operator]


def test_a_write_that_never_got_the_lock_is_logged_as_waiting(
    slow_write_engine: Any, caplog: pytest.LogCaptureFixture
) -> None:
    with slow_write_engine.connect() as holder, slow_write_engine.connect() as waiter:
        waiter.execute(text("PRAGMA busy_timeout=150"))
        holder.execute(text("INSERT INTO t VALUES (1)"))
        with pytest.raises(OperationalError, match="locked"):
            waiter.execute(text("DELETE FROM t"))
        waiter.rollback()
        waited = [r.args for r in _slow_writes(caplog)]
        holder.rollback()
    ((_total, first_statement_s, held_s, sql),) = waited  # type: ignore[misc]
    assert sql == "DELETE FROM t" and first_statement_s >= 0.1 and held_s == 0  # type: ignore[operator]
