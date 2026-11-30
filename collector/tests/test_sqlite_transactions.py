from __future__ import annotations

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from pathlib import Path
from threading import Barrier, Event
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from collector.app import _init_db, create_app

_API_KEY = "test-key"
_AUTH = {"Authorization": f"Bearer {_API_KEY}"}


def test_memory_paths_are_rejected_and_file_database_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = sqlite3.connect
    connect_calls = 0

    def traced_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        nonlocal connect_calls
        connect_calls += 1
        return connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    for db_path in (":memory:", "file::memory:", "file:memdb1?mode=memory&cache=shared"):
        with pytest.raises(ValueError, match="file-backed"):
            create_app(db_path)
        assert connect_calls == 0

    db_path = str(tmp_path / "collector.db")
    with TestClient(create_app(db_path)) as client:
        assert client.get("/words").status_code == 200
    assert connect_calls > 0


def test_wal_mode_failure_names_database_and_actual_mode() -> None:
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = ("delete",)
    db_path = "/var/lib/collector.db"

    with pytest.raises(RuntimeError) as error:
        _init_db(conn, db_path)

    assert db_path in str(error.value)
    assert "journal_mode='delete'" in str(error.value)


def test_concurrent_refusals_commit_every_201(tmp_path: Path) -> None:
    db_path = str(tmp_path / "collector.db")
    start = Barrier(8, timeout=15)
    with TestClient(create_app(db_path, api_key=_API_KEY), raise_server_exceptions=False) as client:
        def post_batch(worker: int) -> set[tuple[str, str]]:
            with closing(sqlite3.connect(db_path)) as reader:
                start.wait()
                accepted = set()
                for number in range(25):
                    record = (f"request-{worker}-{number}", f"preview-{worker}-{number}")
                    response = client.post("/refusals", json={
                        "model": "m", "request_id": record[0], "input_preview": record[1],
                    }, headers=_AUTH)
                    assert response.status_code == 201, response.text
                    assert reader.execute(
                        "SELECT input_preview FROM refusals WHERE request_id = ?", (record[0],),
                    ).fetchone() == (record[1],)
                    accepted.add(record)
                return accepted

        with ThreadPoolExecutor(max_workers=8) as pool:
            accepted = set().union(*pool.map(post_batch, range(8)))

    with closing(sqlite3.connect(db_path)) as db:
        stored = db.execute("SELECT request_id, input_preview FROM refusals").fetchall()
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    assert len(stored) == len(accepted) == 200
    assert set(stored) == accepted


def test_stats_snapshot_with_concurrent_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    counted, resume = Event(), Event()

    class PausedReader(sqlite3.Connection):
        def execute(self, sql: str, parameters: tuple[object, ...] = ()) -> sqlite3.Cursor:
            if "WHERE date(created_at)" in sql:
                # The first count has already been fetched; pause before the second SELECT.
                counted.set()
                assert resume.wait(15), "stats never resumed"
            return super().execute(sql, parameters)

    monkeypatch.setattr(sqlite3, "connect", partial(sqlite3.connect, factory=PausedReader))
    with TestClient(create_app(str(tmp_path / "collector.db"), api_key=_API_KEY)) as client:
        assert client.post("/refusals", json={"model": "before"}, headers=_AUTH).status_code == 201
        with ThreadPoolExecutor(max_workers=1) as pool:
            request = pool.submit(client.get, "/stats")
            try:
                assert counted.wait(15), "stats never reached its second SELECT"
                assert client.post(
                    "/refusals", json={"model": "during"}, headers=_AUTH,
                ).status_code == 201
                assert client.post(
                    "/words", json={"word": "during"}, headers=_AUTH,
                ).status_code == 201
            finally:
                resume.set()
            response = request.result(timeout=15)

        assert response.status_code == 200
        snapshot = response.json()
        assert snapshot["total_refusals"] == sum(snapshot["refusals_by_model"].values()) == 1
        assert snapshot["refusals_by_model"] == {"before": 1}
        assert snapshot["word_count"] == 0
        assert [row["model"] for row in snapshot["recent_refusals"]] == ["before"]
        current = client.get("/stats").json()
        assert current["total_refusals"] == len(current["recent_refusals"]) == 2
        assert current["refusals_by_model"] == {"before": 1, "during": 1}
        assert current["word_count"] == 1


def test_migrate_baseline_database_twice(tmp_path: Path) -> None:
    db_path = str(tmp_path / "collector.db")
    with closing(sqlite3.connect(db_path)) as db, db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS refusals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            model TEXT NOT NULL,
            provider TEXT DEFAULT '',
            source_project TEXT DEFAULT '',
            request_id TEXT DEFAULT '',
            input_preview TEXT DEFAULT '',
            response_preview TEXT DEFAULT '',
            message_count INTEGER DEFAULT 0,
            has_images INTEGER DEFAULT 0,
            detection_layer TEXT DEFAULT '',
            http_status INTEGER,
            finish_reason TEXT,
            fallback_model TEXT,
            fallback_chain TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """)
        db.execute("INSERT INTO refusals (model, request_id) VALUES ('legacy', 'old')")

    for _ in range(2):
        with TestClient(create_app(db_path)) as client:
            with closing(sqlite3.connect(db_path)) as db:
                assert [c[1] for c in db.execute("PRAGMA table_info(refusals)")].count("evidence") == 1
                assert db.execute("SELECT model, request_id, evidence FROM refusals").fetchall() == [
                    ("legacy", "old", None),
                ]
            row, = client.get("/stats").json()["recent_refusals"]
            assert (row["model"], row["evidence"]) == ("legacy", None)


@pytest.mark.parametrize(("method", "path", "table", "operation", "payload"), [
    ("POST", "/refusals", "refusals", "INSERT", {"model": "bad"}),
    ("POST", "/words", "words", "INSERT", {"word": "bad"}),
    ("DELETE", "/words/keep", "words", "DELETE", None),
])
def test_failing_write_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str, path: str, table: str,
    operation: str, payload: dict[str, str] | None,
) -> None:
    connect = sqlite3.connect
    statements: list[str] = []

    def traced_connection(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", traced_connection)
    db_path = str(tmp_path / "collector.db")
    with TestClient(create_app(db_path, api_key=_API_KEY), raise_server_exceptions=False) as client:
        assert client.post("/words", json={"word": "keep"}, headers=_AUTH).status_code == 201
        with closing(connect(db_path)) as db:
            # Unlike ABORT, FAIL leaves the statement's preceding row mutation in the transaction.
            db.executescript(f"""
                CREATE TRIGGER fail_after_write AFTER {operation} ON {table}
                BEGIN SELECT RAISE(FAIL, 'failed after mutation'); END;
            """)
            statements.clear()
            assert client.request(method, path, json=payload, headers=_AUTH).status_code == 500
            assert statements[0] == "BEGIN IMMEDIATE"
            assert statements[-1] == "ROLLBACK"
            assert db.execute("SELECT model FROM refusals").fetchall() == []
            assert db.execute("SELECT word FROM words").fetchall() == [("keep",)]


def test_commit_failure_is_500_and_releases_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = sqlite3.connect

    def with_foreign_keys(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.execute("PRAGMA foreign_keys=ON")
        return db

    monkeypatch.setattr(sqlite3, "connect", with_foreign_keys)
    db_path = str(tmp_path / "collector.db")
    with TestClient(create_app(db_path, api_key=_API_KEY), raise_server_exceptions=False) as client:
        with closing(connect(db_path)) as observer:
            observer.executescript("""
                CREATE TABLE parent (id INTEGER PRIMARY KEY);
                CREATE TABLE child (
                    parent_id REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED
                );
                CREATE TRIGGER fail_on_commit AFTER INSERT ON refusals WHEN NEW.model = 'bad'
                BEGIN INSERT INTO child VALUES (1); END;
            """)
            assert client.post("/refusals", json={"model": "bad"}, headers=_AUTH).status_code == 500
            assert observer.execute("SELECT model FROM refusals").fetchall() == []
            assert client.post(
                "/refusals", json={"model": "good"}, headers=_AUTH,
            ).status_code == 201
            assert observer.execute("SELECT model FROM refusals").fetchall() == [("good",)]


def test_no_open_database_fds_after_requests(tmp_path: Path) -> None:
    db_path = str(tmp_path / "collector.db")
    db_files = {db_path, f"{db_path}-wal", f"{db_path}-shm"}
    with TestClient(create_app(db_path)) as client:
        for _ in range(500):
            assert client.get("/words").status_code == 200
        open_files = [os.path.realpath(f"/proc/self/fd/{fd}") for fd in os.listdir("/proc/self/fd")]
        assert db_files.isdisjoint(open_files)
