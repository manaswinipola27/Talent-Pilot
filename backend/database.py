"""
Database client singleton: uses Supabase when configured & reachable,
and falls back to a local SQLite store with schema parity otherwise.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
from typing import Any, Iterator
from urllib.parse import urlparse
import uuid

import httpx

from config import settings

logger = logging.getLogger(__name__)

_client: Any = None
_client_mode: str = "uninitialized"
_init_lock = threading.Lock()

_TABLE_SCHEMAS: dict[str, str] = {
    "users": """
        CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """,
    "resume_reports": """
        CREATE TABLE IF NOT EXISTS resume_reports (
            id TEXT PRIMARY KEY,
            user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
            filename TEXT,
            skills TEXT DEFAULT '[]',
            gaps TEXT DEFAULT '[]',
            summary TEXT,
            readiness_score INTEGER DEFAULT 0,
            created_at TEXT NOT NULL
        )
    """,
    "learning_plans": """
        CREATE TABLE IF NOT EXISTS learning_plans (
            id TEXT PRIMARY KEY,
            user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
            target_role TEXT NOT NULL,
            plan TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """,
    "interview_sessions": """
        CREATE TABLE IF NOT EXISTS interview_sessions (
            id TEXT PRIMARY KEY,
            user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
            role TEXT NOT NULL,
            level TEXT DEFAULT 'Mid',
            questions TEXT NOT NULL,
            answers TEXT DEFAULT '[]',
            status TEXT DEFAULT 'in_progress',
            created_at TEXT NOT NULL
        )
    """,
    "quizzes": """
        CREATE TABLE IF NOT EXISTS quizzes (
            id TEXT PRIMARY KEY,
            user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
            topic TEXT NOT NULL,
            questions TEXT NOT NULL,
            responses TEXT DEFAULT '{}',
            score INTEGER,
            status TEXT DEFAULT 'pending',
            created_at TEXT NOT NULL
        )
    """,
}

_TABLE_COLUMNS: dict[str, set[str]] = {
    "users": {"id", "name", "email", "password_hash", "created_at"},
    "resume_reports": {"id", "user_id", "filename", "skills", "gaps", "summary", "readiness_score", "created_at"},
    "learning_plans": {"id", "user_id", "target_role", "plan", "created_at"},
    "interview_sessions": {"id", "user_id", "role", "level", "questions", "answers", "status", "created_at"},
    "quizzes": {"id", "user_id", "topic", "questions", "responses", "score", "status", "created_at"},
}

_JSON_COLUMNS: set[str] = {"skills", "gaps", "plan", "questions", "answers", "responses"}


def _validate_identifier(name: str, allowed: set[str], kind: str) -> str:
    cleaned = name.strip()
    if cleaned not in allowed:
        raise ValueError(f"Unsupported {kind}: {cleaned}")
    return cleaned


def _serialize_value(col: str, val: Any) -> Any:
    if col in _JSON_COLUMNS and isinstance(val, (dict, list)):
        return json.dumps(val)
    return val


def _deserialize_row(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    for col in _JSON_COLUMNS:
        if col in out and isinstance(out[col], str):
            try:
                out[col] = json.loads(out[col])
            except json.JSONDecodeError:
                pass
    return out


class _SQLiteQueryBuilder:
    def __init__(self, client: "LocalSQLiteClient", table: str):
        self._client = client
        self._table = _validate_identifier(table, set(_TABLE_COLUMNS), "table")
        self._allowed_cols = _TABLE_COLUMNS[self._table]
        self._op: str = "select"
        self._select_cols: str = "*"
        self._payload: Any = None
        self._filters: list[tuple[str, Any]] = []
        self._order_by: tuple[str, bool] | None = None
        self._limit_val: int | None = None

    def select(self, columns: str = "*") -> "_SQLiteQueryBuilder":
        self._op = "select"
        self._select_cols = columns
        return self

    def insert(self, data: dict[str, Any] | list[dict[str, Any]]) -> "_SQLiteQueryBuilder":
        self._op = "insert"
        self._payload = data
        return self

    def upsert(self, data: dict[str, Any] | list[dict[str, Any]], **_kwargs: Any) -> "_SQLiteQueryBuilder":
        self._op = "upsert"
        self._payload = data
        return self

    def update(self, data: dict[str, Any]) -> "_SQLiteQueryBuilder":
        self._op = "update"
        self._payload = data
        return self

    def eq(self, column: str, value: Any) -> "_SQLiteQueryBuilder":
        col = _validate_identifier(column, self._allowed_cols, "column")
        self._filters.append((col, value))
        return self

    def order(self, column: str, desc: bool = False) -> "_SQLiteQueryBuilder":
        col = _validate_identifier(column, self._allowed_cols, "column")
        self._order_by = (col, desc)
        return self

    def limit(self, count: int) -> "_SQLiteQueryBuilder":
        self._limit_val = max(0, int(count))
        return self

    def _where_clause(self) -> tuple[str, list[Any]]:
        if not self._filters:
            return "", []
        clauses = [f"{col} = ?" for col, _ in self._filters]
        params = [val for _, val in self._filters]
        return " WHERE " + " AND ".join(clauses), params

    def _prepare_row(self, raw: dict[str, Any]) -> dict[str, Any]:
        row = {
            _validate_identifier(k, self._allowed_cols, "column"): _serialize_value(k, v)
            for k, v in raw.items()
        }
        row.setdefault("id", str(uuid.uuid4()))
        row.setdefault("created_at", datetime.now(timezone.utc).isoformat())
        return row

    def execute(self) -> SimpleNamespace:
        with self._client.lock, self._client.connect() as conn:
            if self._op == "select":
                if self._select_cols.strip() == "*":
                    cols_sql = "*"
                else:
                    cols = [
                        _validate_identifier(c, self._allowed_cols, "column")
                        for c in self._select_cols.split(",")
                        if c.strip()
                    ]
                    cols_sql = ", ".join(cols) if cols else "*"
                where_sql, params = self._where_clause()
                sql = f"SELECT {cols_sql} FROM {self._table}{where_sql}"
                if self._order_by:
                    col, desc = self._order_by
                    sql += f" ORDER BY {col} {'DESC' if desc else 'ASC'}"
                if self._limit_val is not None:
                    sql += f" LIMIT {self._limit_val}"
                rows = conn.execute(sql, params).fetchall()
                return SimpleNamespace(data=[_deserialize_row(r) for r in rows])

            if self._op in ("insert", "upsert"):
                items = self._payload if isinstance(self._payload, list) else [self._payload]
                inserted: list[dict[str, Any]] = []
                verb = "INSERT OR REPLACE" if self._op == "upsert" else "INSERT"
                for item in items:
                    row = self._prepare_row(item)
                    cols = list(row.keys())
                    placeholders = ", ".join("?" for _ in cols)
                    sql = f"{verb} INTO {self._table} ({', '.join(cols)}) VALUES ({placeholders})"
                    conn.execute(sql, [row[c] for c in cols])
                    fetched = conn.execute(
                        f"SELECT * FROM {self._table} WHERE id = ?", (row["id"],)
                    ).fetchone()
                    if fetched is not None:
                        inserted.append(_deserialize_row(fetched))
                conn.commit()
                return SimpleNamespace(data=inserted)

            if self._op == "update":
                updates = {
                    _validate_identifier(k, self._allowed_cols, "column"): _serialize_value(k, v)
                    for k, v in self._payload.items()
                }
                where_sql, where_params = self._where_clause()
                set_sql = ", ".join(f"{col} = ?" for col in updates)
                sql = f"UPDATE {self._table} SET {set_sql}{where_sql}"
                conn.execute(sql, [*updates.values(), *where_params])
                rows = conn.execute(
                    f"SELECT * FROM {self._table}{where_sql}", where_params
                ).fetchall()
                conn.commit()
                return SimpleNamespace(data=[_deserialize_row(r) for r in rows])

            raise ValueError(f"Unsupported operation: {self._op}")


class LocalSQLiteClient:
    """Minimal PostgREST-compatible SQLite fallback client."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.lock = threading.Lock()
        self._init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.lock, self.connect() as conn:
            for ddl in _TABLE_SCHEMAS.values():
                conn.execute(ddl)
            conn.commit()

    def table(self, table_name: str) -> _SQLiteQueryBuilder:
        return _SQLiteQueryBuilder(self, table_name)


def _create_sqlite_fallback() -> LocalSQLiteClient:
    preferred = Path(__file__).resolve().parent / "local_dev.db"
    try:
        return LocalSQLiteClient(preferred)
    except (OSError, sqlite3.Error):
        fallback = Path(tempfile.gettempdir()) / "talent_pilot.db"
        return LocalSQLiteClient(fallback)


def _supabase_is_reachable(url: str, key: str) -> bool:
    if not url or not key or "your-project" in url or "your_supabase" in key:
        return False
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    try:
        resp = httpx.head(
            f"{url.rstrip('/')}/rest/v1/",
            headers={"apikey": key},
            timeout=3.0,
        )
        return resp.status_code < 500
    except httpx.HTTPError as exc:
        logger.warning("Supabase endpoint %s unreachable (%s); falling back to SQLite.", url, exc)
        return False


def get_database_mode() -> str:
    return _client_mode


def get_supabase() -> Any:
    global _client, _client_mode
    if _client is not None:
        return _client

    with _init_lock:
        if _client is not None:
            return _client

        url = (settings.SUPABASE_URL or "").strip()
        key = (settings.SUPABASE_SERVICE_ROLE_KEY or "").strip()

        if _supabase_is_reachable(url, key):
            from supabase import create_client

            _client = create_client(url, key)
            _client_mode = "supabase"
        else:
            _client = _create_sqlite_fallback()
            _client_mode = "sqlite_fallback"
            logger.warning("Using local SQLite fallback at %s", _client.db_path)

    return _client
