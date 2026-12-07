"""SQLite connection helpers and schema setup for gri.db.
Writers (generator, ingestion) open read-write; the concierge and analytics open read-only."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from app.config import settings

SCHEMA_PATH = Path(__file__).parent / "data" / "schema.sql"


def connect(path: Path | str | None = None, readonly: bool = False) -> sqlite3.Connection:
    """Open the database with dict-like rows; read-only mode makes any write fail.
    The concierge uses connect(readonly=True), so even a bug can't change data."""
    db_path = Path(path or settings.db_path)
    if readonly:
        if not db_path.exists():
            raise FileNotFoundError(f"Database not found: {db_path}. Run the data generator first.")
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    else:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """Create every table, the FTS5 index and the indexes if they don't exist yet.
    Safe to run repeatedly; used by the generator, ingestion and tests (with tmp_path databases)."""
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.commit()
