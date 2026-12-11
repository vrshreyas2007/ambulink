import os
import sqlite3
import threading
from typing import Any, Optional

from config import Config

_DB_LOCK = threading.RLock()


def get_db(db_path: Optional[str] = None) -> sqlite3.Connection:
    """Create a SQLite connection with foreign keys enabled and dict-like row access."""
    path = db_path or Config.DATABASE_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def init_db(db_path: Optional[str] = None) -> None:
    """Initialize all database tables from schema.sql if not already present."""
    schema_file = os.path.join(os.path.dirname(__file__), "schema.sql")
    with open(schema_file, "r", encoding="utf-8") as f:
        schema_sql = f.read()
    with _DB_LOCK:
        conn = get_db(db_path)
        try:
            conn.executescript(schema_sql)
            # Idempotent column migrations for existing databases
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(emergency_sessions)").fetchall()
            }
            new_columns = [
                ("patient_from_location", "TEXT NULL"),
                ("patient_pickup_lat", "REAL NULL"),
                ("patient_pickup_lng", "REAL NULL"),
                ("hospital_to_location", "TEXT NULL"),
                ("hospital_dest_lat", "REAL NULL"),
                ("hospital_dest_lng", "REAL NULL"),
                ("trip_waypoints_json", "TEXT NULL"),
                ("leg1_distance_meters", "REAL NULL"),
                ("leg1_duration_sec", "REAL NULL"),
                ("leg2_distance_meters", "REAL NULL"),
                ("leg2_duration_sec", "REAL NULL"),
            ]
            for col_name, col_def in new_columns:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE emergency_sessions ADD COLUMN {col_name} {col_def}")
            conn.commit()
        finally:
            conn.close()


def rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(r) for r in rows]


def row_to_dict(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
    return dict(row) if row is not None else None


def query_all(
    sql: str, params: tuple[Any, ...] = (), db_path: Optional[str] = None
) -> list[dict[str, Any]]:
    with _DB_LOCK:
        conn = get_db(db_path)
        try:
            cur = conn.execute(sql, params)
            return rows_to_dicts(cur.fetchall())
        finally:
            conn.close()


def query_one(
    sql: str, params: tuple[Any, ...] = (), db_path: Optional[str] = None
) -> Optional[dict[str, Any]]:
    with _DB_LOCK:
        conn = get_db(db_path)
        try:
            cur = conn.execute(sql, params)
            return row_to_dict(cur.fetchone())
        finally:
            conn.close()


def execute_db(
    sql: str, params: tuple[Any, ...] = (), db_path: Optional[str] = None
) -> int:
    """Execute an INSERT/UPDATE/DELETE statement and return lastrowid (or rowcount for updates)."""
    with _DB_LOCK:
        conn = get_db(db_path)
        try:
            cur = conn.execute(sql, params)
            conn.commit()
            return cur.lastrowid if cur.lastrowid else cur.rowcount
        finally:
            conn.close()
