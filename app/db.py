"""SQLite persistence for the cold-store intake API."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from decimal import Decimal
from typing import Optional

from .services import Check

DB_PATH = os.environ.get("COLD_STORE_DB", "coldstore.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    batch_id      TEXT PRIMARY KEY,
    probe_id      TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS records (
    batch_id      TEXT NOT NULL REFERENCES batches(batch_id),
    sample_id     INTEGER NOT NULL,
    temp_code     INTEGER NOT NULL,
    position      INTEGER NOT NULL,
    PRIMARY KEY (batch_id, sample_id)
);

CREATE TABLE IF NOT EXISTS checks (
    check_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id      TEXT NOT NULL REFERENCES batches(batch_id),
    version       INTEGER NOT NULL,
    sample_id     INTEGER NOT NULL,
    low_c         TEXT NOT NULL,
    high_c        TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_checks_batch ON checks(batch_id, check_id);
CREATE INDEX IF NOT EXISTS idx_records_batch ON records(batch_id, position);
"""


def get_db_path() -> str:
    return DB_PATH


def connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(db_path: Optional[str] = None) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection):
    """Serialize writers so stale-version checks cannot interleave."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def insert_batch(conn: sqlite3.Connection, batch_id: str, probe_id: str,
                 records: list[tuple[int, int]]) -> None:
    conn.execute(
        "INSERT INTO batches (batch_id, probe_id) VALUES (?, ?)",
        (batch_id, probe_id),
    )
    conn.executemany(
        "INSERT INTO records (batch_id, sample_id, temp_code, position) "
        "VALUES (?, ?, ?, ?)",
        [(batch_id, sample_id, temp_code, pos)
         for pos, (sample_id, temp_code) in enumerate(records)],
    )


def get_batch(conn: sqlite3.Connection, batch_id: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM batches WHERE batch_id = ?", (batch_id,)
    ).fetchone()


def get_records(conn: sqlite3.Connection, batch_id: str) -> list[tuple[int, int]]:
    rows = conn.execute(
        "SELECT sample_id, temp_code FROM records "
        "WHERE batch_id = ? ORDER BY position",
        (batch_id,),
    ).fetchall()
    return [(row["sample_id"], row["temp_code"]) for row in rows]


def sample_exists(conn: sqlite3.Connection, batch_id: str, sample_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM records WHERE batch_id = ? AND sample_id = ?",
        (batch_id, sample_id),
    ).fetchone()
    return row is not None


def current_version(conn: sqlite3.Connection, batch_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(version), 0) AS v FROM checks WHERE batch_id = ?",
        (batch_id,),
    ).fetchone()
    return int(row["v"])


def insert_check(conn: sqlite3.Connection, batch_id: str, version: int,
                 sample_id: int, low: Decimal, high: Decimal) -> int:
    cur = conn.execute(
        "INSERT INTO checks (batch_id, version, sample_id, low_c, high_c) "
        "VALUES (?, ?, ?, ?, ?)",
        (batch_id, version, sample_id, str(low), str(high)),
    )
    return int(cur.lastrowid)


def get_checks(conn: sqlite3.Connection, batch_id: str,
               max_version: Optional[int] = None) -> list[Check]:
    if max_version is None:
        rows = conn.execute(
            "SELECT check_id, version, sample_id, low_c, high_c FROM checks "
            "WHERE batch_id = ? ORDER BY check_id",
            (batch_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT check_id, version, sample_id, low_c, high_c FROM checks "
            "WHERE batch_id = ? AND version <= ? ORDER BY check_id",
            (batch_id, max_version),
        ).fetchall()
    return [
        Check(
            check_id=row["check_id"],
            version=row["version"],
            sample_id=row["sample_id"],
            low_c=Decimal(row["low_c"]),
            high_c=Decimal(row["high_c"]),
        )
        for row in rows
    ]


def get_active_checks(conn: sqlite3.Connection, batch_id: str) -> list[Check]:
    """Current checks in force: newest check row per sample (highest check_id)."""
    rows = conn.execute(
        "SELECT c.check_id, c.version, c.sample_id, c.low_c, c.high_c "
        "FROM checks c "
        "JOIN (SELECT sample_id, MAX(check_id) AS max_id FROM checks "
        "      WHERE batch_id = ? GROUP BY sample_id) m "
        "  ON m.max_id = c.check_id "
        "WHERE c.batch_id = ? ORDER BY c.check_id",
        (batch_id, batch_id),
    ).fetchall()
    return [
        Check(
            check_id=row["check_id"],
            version=row["version"],
            sample_id=row["sample_id"],
            low_c=Decimal(row["low_c"]),
            high_c=Decimal(row["high_c"]),
        )
        for row in rows
    ]


def get_check_by_id(
    conn: sqlite3.Connection, batch_id: str, check_id: int
) -> Optional[Check]:
    row = conn.execute(
        "SELECT check_id, version, sample_id, low_c, high_c FROM checks "
        "WHERE batch_id = ? AND check_id = ?",
        (batch_id, check_id),
    ).fetchone()
    if row is None:
        return None
    return Check(
        check_id=row["check_id"],
        version=row["version"],
        sample_id=row["sample_id"],
        low_c=Decimal(row["low_c"]),
        high_c=Decimal(row["high_c"]),
    )


def insert_retest_group(
    conn: sqlite3.Connection,
    batch_id: str,
    version: int,
    items: list[tuple[int, Decimal, Decimal]],
) -> list[int]:
    """Insert a whole retest group at one shared new check version.

    ``items`` holds (sample_id, low, high) tuples ordered as submitted. The
    caller runs this inside a write transaction so any failure rolls back
    every row together.
    """
    check_ids: list[int] = []
    for sample_id, low, high in items:
        cur = conn.execute(
            "INSERT INTO checks (batch_id, version, sample_id, low_c, high_c) "
            "VALUES (?, ?, ?, ?, ?)",
            (batch_id, version, sample_id, str(low), str(high)),
        )
        check_ids.append(int(cur.lastrowid))
    return check_ids


def list_batches(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT b.batch_id, b.probe_id, b.created_at, "
        "COUNT(r.sample_id) AS record_count, "
        "COALESCE((SELECT MAX(version) FROM checks c WHERE c.batch_id = b.batch_id), 0) AS version "
        "FROM batches b LEFT JOIN records r ON r.batch_id = b.batch_id "
        "GROUP BY b.batch_id ORDER BY b.created_at"
    ).fetchall()
