
"""
duplicate_check.py

Safe duplicate-message checking for DLQ recovery.

verify() is READ-ONLY.
mark_processed() must only be called after independently verified recovery.
"""

from __future__ import annotations

import sqlite3
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import config_loader

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent


def _db_path() -> Path:
    cfg = config_loader.duplicate_check()
    return ROOT / cfg.get("dbPath", "dlq-audit.sqlite3")


def _table() -> str:
    table_name = config_loader.duplicate_check().get(
        "tableName", "processed_messages"
    )

    # Only allow safe SQLite table identifiers.
    if not table_name.replace("_", "").isalnum():
        raise ValueError("Invalid duplicate-check table name")

    return table_name


def _get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path(), timeout=10)

    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_table()} (
            message_id TEXT PRIMARY KEY,
            processed_at TEXT NOT NULL,
            operator_id TEXT DEFAULT ''
        )
        """
    )

    conn.commit()
    return conn


def verify(
    message_id: str,
) -> Literal["unique", "duplicate", "inconclusive"]:
    """
    Check processed-message history without modifying it.

    Returns:
        duplicate:
            Message was previously marked processed.

        unique:
            No matching processed-message record exists.

        inconclusive:
            Message ID is missing or verification failed.

    'unique' does NOT mean replay is safe.
    """

    mid = (message_id or "").strip()

    if not mid:
        return "inconclusive"

    conn = None

    try:
        conn = _get_conn()

        cur = conn.execute(
            f"""
            SELECT 1
            FROM {_table()}
            WHERE message_id = ?
            LIMIT 1
            """,
            (mid,),
        )

        if cur.fetchone():
            return "duplicate"

        # Important: do NOT insert here.
        return "unique"

    except (sqlite3.Error, ValueError) as exc:
        logger.error("Duplicate verification failed: %s", exc)
        return "inconclusive"

    finally:
        if conn is not None:
            conn.close()


def mark_processed(
    message_id: str,
    operator_id: str = "",
) -> bool:
    """
    Mark a message processed ONLY after independently verified recovery.

    Never call this after:
    - AI analysis
    - Destination probe
    - Dry-run
    - Approval
    - Replay attempt without verified outcome
    """

    mid = (message_id or "").strip()

    if not mid:
        logger.warning("Cannot mark processed: missing message ID")
        return False

    conn = None

    try:
        conn = _get_conn()

        now = datetime.now(timezone.utc).isoformat()

        conn.execute(
            f"""
            INSERT INTO {_table()}
                (message_id, processed_at, operator_id)
            VALUES (?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
                processed_at = excluded.processed_at,
                operator_id = excluded.operator_id
            """,
            (mid, now, operator_id),
        )

        conn.commit()
        logger.info("Processed-message record updated")
        return True

    except (sqlite3.Error, ValueError) as exc:
        logger.error("Failed to mark message processed: %s", exc)
        return False

    finally:
        if conn is not None:
            conn.close()
