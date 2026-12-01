
"""
case_store.py

Persistent DLQ case storage using SQLite.

Safety:
- Cases are reused for the same stable message identity.
- Empty message IDs do not produce a shared identity.
- A message disappearing from the DLQ does NOT prove resolution.
- RESOLVED requires explicit verified_resolution=True.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import config_loader

ROOT = Path(__file__).resolve().parent


def _db_path() -> Path:
    cfg = config_loader.duplicate_check()
    return ROOT / cfg.get("dbPath", "dlq-audit.sqlite3")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _identity_key(
    qmgr: str,
    dlq_name: str,
    message_id: str,
) -> Optional[str]:
    """
    Generate a stable identity for a DLQ message.

    No identity is generated if message ID is missing.
    """

    message_id = (message_id or "").strip()

    if not message_id:
        return None

    raw = f"{qmgr}|{dlq_name}|{message_id}"

    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path(), timeout=10)
    conn.row_factory = sqlite3.Row

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cases (
            case_id TEXT PRIMARY KEY,
            trigger_type TEXT NOT NULL,
            qmgr TEXT NOT NULL,
            dlq_name TEXT NOT NULL,
            message_id TEXT DEFAULT '',
            correl_id TEXT DEFAULT '',
            order_id TEXT DEFAULT '',
            reason_code INTEGER DEFAULT 0,
            reason_name TEXT DEFAULT '',
            failure_class TEXT DEFAULT 'Unknown',
            root_cause TEXT DEFAULT '',
            remediation TEXT DEFAULT '',
            status TEXT NOT NULL,
            guardrail_state TEXT DEFAULT 'APPROVED',
            evidence_json TEXT DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )

    # Migration: add identity_key to older database versions.
    columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(cases)").fetchall()
    }

    if "identity_key" not in columns:
        conn.execute(
            "ALTER TABLE cases ADD COLUMN identity_key TEXT"
        )

    # Unique index allows one stable case per message identity.
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS
        idx_cases_identity_key
        ON cases(identity_key)
        WHERE identity_key IS NOT NULL
        """
    )

    conn.commit()
    return conn


def create_case(
    trigger_type: str,
    qmgr: str,
    dlq_name: str,
    message_id: str = "",
    correl_id: str = "",
    order_id: str = "",
    reason_code: int = 0,
    reason_name: str = "",
    failure_class: str = "Unknown",
    root_cause: str = "",
    remediation: str = "",
    status: str = "OPEN",
    guardrail_state: str = "PENDING_APPROVAL",
    evidence: Optional[dict[str, Any]] = None,
    verified_resolution: bool = False,
) -> str:
    """
    Create a new case or update the existing case for this message.

    Repeated analysis of the same message reuses the case.

    RESOLVED is not accepted unless verified_resolution=True.
    """

    qmgr = qmgr or ""
    dlq_name = dlq_name or ""
    message_id = message_id or ""

    identity = _identity_key(
        qmgr,
        dlq_name,
        message_id,
    )

    # Prevent unsupported automatic resolution.
    if status == "RESOLVED" and not verified_resolution:
        status = "OUTCOME_UNKNOWN"

    now = _now()
    evidence_json = json.dumps(evidence or {}, default=str)

    conn = _get_conn()

    try:
        # Look for an existing case for the same message.
        existing = None

        if identity:
            existing = conn.execute(
                """
                SELECT case_id
                FROM cases
                WHERE identity_key = ?
                LIMIT 1
                """,
                (identity,),
            ).fetchone()

        if existing:
            case_id = existing["case_id"]

            conn.execute(
                """
                UPDATE cases
                SET trigger_type = ?,
                    qmgr = ?,
                    dlq_name = ?,
                    message_id = ?,
                    correl_id = ?,
                    order_id = ?,
                    reason_code = ?,
                    reason_name = ?,
                    failure_class = ?,
                    root_cause = ?,
                    remediation = ?,
                    status = ?,
                    guardrail_state = ?,
                    evidence_json = ?,
                    updated_at = ?
                WHERE case_id = ?
                """,
                (
                    trigger_type,
                    qmgr,
                    dlq_name,
                    message_id,
                    correl_id,
                    order_id,
                    reason_code,
                    reason_name,
                    failure_class,
                    root_cause,
                    remediation,
                    status,
                    guardrail_state,
                    evidence_json,
                    now,
                    case_id,
                ),
            )

            conn.commit()
            return case_id

        case_id = f"CASE-{uuid.uuid4().hex[:8].upper()}"

        conn.execute(
            """
            INSERT INTO cases (
                case_id,
                trigger_type,
                qmgr,
                dlq_name,
                message_id,
                correl_id,
                order_id,
                reason_code,
                reason_name,
                failure_class,
                root_cause,
                remediation,
                status,
                guardrail_state,
                evidence_json,
                created_at,
                updated_at,
                identity_key
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                case_id,
                trigger_type,
                qmgr,
                dlq_name,
                message_id,
                correl_id,
                order_id,
                reason_code,
                reason_name,
                failure_class,
                root_cause,
                remediation,
                status,
                guardrail_state,
                evidence_json,
                now,
                now,
                identity,
            ),
        )

        conn.commit()
        return case_id

    finally:
        conn.close()


def update_case(
    case_id: str,
    status: Optional[str] = None,
    guardrail_state: Optional[str] = None,
    root_cause: Optional[str] = None,
    remediation: Optional[str] = None,
    evidence: Optional[dict[str, Any]] = None,
) -> bool:
    """Update case status, diagnosis, or evidence."""

    # Block accidental false resolution.
    if status == "RESOLVED":
        return False

    conn = _get_conn()

    try:
        fields = ["updated_at = ?"]
        params: list[Any] = [_now()]

        if status is not None:
            fields.append("status = ?")
            params.append(status)

        if guardrail_state is not None:
            fields.append("guardrail_state = ?")
            params.append(guardrail_state)

        if root_cause is not None:
            fields.append("root_cause = ?")
            params.append(root_cause)

        if remediation is not None:
            fields.append("remediation = ?")
            params.append(remediation)

        if evidence is not None:
            fields.append("evidence_json = ?")
            params.append(json.dumps(evidence, default=str))

        params.append(case_id)

        cur = conn.execute(
            f"""
            UPDATE cases
            SET {", ".join(fields)}
            WHERE case_id = ?
            """,
            params,
        )

        conn.commit()
        return cur.rowcount > 0

    finally:
        conn.close()


def mark_resolved(
    case_id: str,
    verification_evidence: dict[str, Any],
) -> bool:
    """
    Explicitly resolve a case after verification evidence is supplied.

    Verification evidence should contain the verified outcome,
    not merely an approval or replay attempt.
    """

    if not verification_evidence:
        return False

    conn = _get_conn()

    try:
        cur = conn.execute(
            """
            UPDATE cases
            SET status = ?,
                guardrail_state = ?,
                evidence_json = ?,
                updated_at = ?
            WHERE case_id = ?
            """,
            (
                "RESOLVED",
                "VERIFIED",
                json.dumps(verification_evidence, default=str),
                _now(),
                case_id,
            ),
        )

        conn.commit()
        return cur.rowcount > 0

    finally:
        conn.close()


def get_case(case_id: str) -> Optional[dict[str, Any]]:
    """Fetch one case by case ID."""

    conn = _get_conn()

    try:
        row = conn.execute(
            "SELECT * FROM cases WHERE case_id = ?",
            (case_id,),
        ).fetchone()

        if not row:
            return None

        result = dict(row)

        try:
            result["evidence"] = json.loads(
                result.pop("evidence_json", "{}")
            )
        except (ValueError, TypeError):
            result["evidence"] = {}

        return result

    finally:
        conn.close()


def get_case_by_message(
    qmgr: str,
    dlq_name: str,
    message_id: str,
) -> Optional[dict[str, Any]]:
    """Find a case using the stable message identity."""

    identity = _identity_key(qmgr, dlq_name, message_id)

    if not identity:
        return None

    conn = _get_conn()

    try:
        row = conn.execute(
            """
            SELECT *
            FROM cases
            WHERE identity_key = ?
            LIMIT 1
            """,
            (identity,),
        ).fetchone()

        if not row:
            return None

        result = dict(row)

        try:
            result["evidence"] = json.loads(
                result.pop("evidence_json", "{}")
            )
        except (ValueError, TypeError):
            result["evidence"] = {}

        return result

    finally:
        conn.close()


def list_cases(limit: int = 50) -> list[dict[str, Any]]:
    """Return recent cases."""

    limit = max(1, min(int(limit), 500))

    conn = _get_conn()

    try:
        rows = conn.execute(
            """
            SELECT *
            FROM cases
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

        result = []

        for row in rows:
            item = dict(row)

            try:
                item["evidence"] = json.loads(
                    item.pop("evidence_json", "{}")
                )
            except (ValueError, TypeError):
                item["evidence"] = {}

            result.append(item)

        return result

    finally:
        conn.close()


def find_similar_cases(
    reason_code: int,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Return historical resolved cases with the same reason code."""

    if not reason_code:
        return []

    limit = max(1, min(int(limit), 100))

    conn = _get_conn()

    try:
        rows = conn.execute(
            """
            SELECT case_id,
                   reason_code,
                   reason_name,
                   failure_class,
                   root_cause,
                   remediation,
                   status
            FROM cases
            WHERE reason_code = ?
              AND status = 'RESOLVED'
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (reason_code, limit),
        ).fetchall()

        return [dict(row) for row in rows]

    finally:
        conn.close()
