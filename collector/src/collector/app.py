from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from contextlib import contextmanager
from typing import Any, Generator
from urllib.parse import parse_qs, urlsplit

import zlx_ops_sdk
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, field_validator

logger = logging.getLogger(__name__)


class WordIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    word: str

    @field_validator("word")
    @classmethod
    def word_must_survive_splitlines(cls, word: str) -> str:
        lines = word.splitlines()
        if word.strip() != word or len(lines) != 1 or lines[0] != word:
            raise ValueError(
                "word must be a single non-empty line without leading/trailing whitespace"
            )
        return word


class RefusalIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str
    provider: str = ""
    source_project: str = ""
    request_id: str = ""
    input_preview: str = ""
    response_preview: str = ""
    message_count: int = 0
    has_images: bool = False
    detection_layer: str = ""
    http_status: int | None = None
    finish_reason: str | None = None
    fallback_model: str | None = None
    fallback_chain: list[str] | None = None
    evidence: dict[str, Any] | None = None


def _serialize_words(words: list[str]) -> str:
    """Canonical word-list text shared by /words.txt and hash (no trailing newline)."""
    return "\n".join(sorted(words))


def _compute_hash(words: list[str]) -> str:
    return hashlib.sha256(_serialize_words(words).encode()).hexdigest()[:16]


def _init_db(conn: sqlite3.Connection, db_path: str) -> None:
    journal_mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
    if journal_mode != "wal":
        raise RuntimeError(
            f"Cannot enable WAL for collector database {db_path!r}: "
            f"SQLite returned journal_mode={journal_mode!r}"
        )
    with conn:
        conn.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS words (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                word TEXT NOT NULL UNIQUE,
                source TEXT DEFAULT 'manual',
                added_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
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
                evidence TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE INDEX IF NOT EXISTS idx_refusals_created ON refusals(created_at);
            CREATE INDEX IF NOT EXISTS idx_refusals_model ON refusals(model);
        """)
        if not any(row["name"] == "evidence" for row in conn.execute("PRAGMA table_info(refusals)")):
            conn.execute("ALTER TABLE refusals ADD COLUMN evidence TEXT")


def create_app(db_path: str = "collector.db", api_key: str = "") -> FastAPI:
    """Create the collector app with a file-backed SQLite database.

    Each request opens its own connection, so in-memory databases are not
    shared across requests and are unsupported.
    """
    uri = urlsplit(db_path)
    if db_path == ":memory:" or (
        uri.scheme == "file"
        and (uri.path == ":memory:" or parse_qs(uri.query).get("mode") == ["memory"])
    ):
        raise ValueError(
            "collector uses a separate SQLite connection for each request and requires a "
            "file-backed SQLite database; use COLLECTOR_DB_PATH=/data/collector.db"
        )

    app = FastAPI(title="llm-compat-collector")
    if not api_key:
        logger.warning(
            "COLLECTOR_API_KEY is not configured; all write routes will be rejected"
        )

    @contextmanager
    def get_db() -> Generator[sqlite3.Connection, None, None]:
        conn = sqlite3.connect(db_path, timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            yield conn
        finally:
            conn.close()

    with get_db() as conn:
        _init_db(conn, db_path)

    def _require_auth(request: Request) -> None:
        if not api_key:
            raise HTTPException(
                status_code=503,
                detail="COLLECTOR_API_KEY is not configured; write routes are disabled",
            )
        auth = request.headers.get("Authorization", "")
        if auth != f"Bearer {api_key}":
            raise HTTPException(status_code=401, detail="Invalid or missing API key")

    @app.post("/refusals", status_code=201, dependencies=[Depends(_require_auth)])
    def report_refusal(body: RefusalIn) -> dict[str, str]:
        evidence = (
            json.dumps(body.evidence, ensure_ascii=False, allow_nan=False)
            if body.evidence is not None else None
        )
        # sqlite3 commits on a clean exit and rolls back even if the commit itself fails.
        with get_db() as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO refusals"
                " (model, provider, source_project, request_id,"
                "  input_preview, response_preview, message_count, has_images,"
                "  detection_layer, http_status, finish_reason,"
                "  fallback_model, fallback_chain, evidence)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    body.model, body.provider, body.source_project, body.request_id,
                    body.input_preview, body.response_preview, body.message_count,
                    int(body.has_images),
                    body.detection_layer, body.http_status, body.finish_reason,
                    body.fallback_model,
                    json.dumps(body.fallback_chain) if body.fallback_chain is not None else None,
                    evidence,
                ),
            )
        return {"status": "created"}

    @app.get("/words")
    def list_words() -> dict[str, Any]:
        with get_db() as db:
            rows = db.execute("SELECT word FROM words ORDER BY word").fetchall()
            words = [r["word"] for r in rows]
            return {"words": words, "hash": _compute_hash(words), "count": len(words)}

    @app.get("/words.txt")
    def list_words_txt() -> PlainTextResponse:
        with get_db() as db:
            rows = db.execute("SELECT word FROM words ORDER BY word").fetchall()
            text = _serialize_words([r["word"] for r in rows])
            return PlainTextResponse(f"{text}\n" if text else "")

    @app.post("/words", status_code=201, dependencies=[Depends(_require_auth)])
    def add_word(body: WordIn) -> dict[str, str]:
        with get_db() as db, db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT INTO words (word) VALUES (?)", (body.word,))
            except sqlite3.IntegrityError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                    raise
                raise HTTPException(status_code=409, detail="Word already exists") from exc
        return {"status": "created"}

    @app.get("/stats")
    def get_stats() -> dict[str, Any]:
        with get_db() as db, db:
            db.execute("BEGIN")
            total = db.execute("SELECT COUNT(*) as c FROM refusals").fetchone()["c"]
            today = db.execute(
                "SELECT COUNT(*) as c FROM refusals WHERE date(created_at) = date('now')"
            ).fetchone()["c"]

            by_model_rows = db.execute(
                "SELECT model, COUNT(*) as c FROM refusals GROUP BY model"
            ).fetchall()
            by_model = {r["model"]: r["c"] for r in by_model_rows}

            word_count = db.execute("SELECT COUNT(*) as c FROM words").fetchone()["c"]

            recent = db.execute(
                "SELECT model, provider, detection_layer, http_status,"
                " input_preview, response_preview, fallback_model, evidence,"
                " created_at as ts"
                " FROM refusals ORDER BY created_at DESC LIMIT 20"
            ).fetchall()

        recent_list = [dict(row) for row in recent]
        for entry in recent_list:
            if entry["evidence"] is not None:
                entry["evidence"] = json.loads(entry["evidence"])

        return {
            "total_refusals": total,
            "refusals_today": today,
            "refusals_by_model": by_model,
            "word_count": word_count,
            "recent_refusals": recent_list,
        }

    @app.get("/words/hash")
    def get_words_hash() -> dict[str, str]:
        with get_db() as db:
            rows = db.execute("SELECT word FROM words ORDER BY word").fetchall()
            words = [r["word"] for r in rows]
            return {"hash": _compute_hash(words)}

    @app.delete("/words/{word}", status_code=204, dependencies=[Depends(_require_auth)])
    def delete_word(word: str) -> None:
        with get_db() as db, db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute("DELETE FROM words WHERE word = ?", (word,))
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Word not found")

    return app


def _default_app() -> FastAPI:
    import os

    zlx_ops_sdk.init(
        "llm-compat-collector",
        repo="zlxlabs/llm-compat",
        server=os.environ.get("SERVER_NAME", "n305"),
        environment=os.environ.get("OPS_ENV", "prod"),
    )
    return create_app(
        db_path=os.environ.get("COLLECTOR_DB_PATH", "/data/collector.db"),
        api_key=os.environ.get("COLLECTOR_API_KEY", ""),
    )


app: FastAPI | None = None


def get_app() -> FastAPI:
    global app
    if app is None:
        app = _default_app()
    return app
