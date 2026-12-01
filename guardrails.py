
"""
guardrails.py

Safety guardrails for the DLQ Resolution Agent.

Approval records a human decision.
Approval DOES NOT execute an MQ action.

Live replay remains disabled until the MQ adapter can:
1. Execute replay safely.
2. Verify the exact destination outcome.
3. Verify removal of the exact message from the DLQ.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Literal, Optional

import approval_log
import duplicate_check


# ---------------------------------------------------------------------
# Safety configuration
# ---------------------------------------------------------------------

LIVE_REPLAY_ENABLED = False

_lock = threading.Lock()

_KILL_SWITCH_ACTIVE = False

_RATE_LIMIT_WINDOW = 60.0
_MAX_OPS_PER_WINDOW = 10

_op_timestamps: list[float] = []

_pending_approvals: dict[str, dict[str, Any]] = {}


# ---------------------------------------------------------------------
# Kill switch
# ---------------------------------------------------------------------

def is_kill_switch_active() -> bool:
    """Return whether the global kill switch is active."""

    with _lock:
        return _KILL_SWITCH_ACTIVE


def set_kill_switch(active: bool) -> bool:
    """Enable or disable the global kill switch."""

    global _KILL_SWITCH_ACTIVE

    with _lock:
        _KILL_SWITCH_ACTIVE = bool(active)
        return _KILL_SWITCH_ACTIVE


# ---------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------

def check_rate_limit() -> tuple[bool, str]:
    """Limit operations to 10 per minute."""

    now = time.monotonic()

    with _lock:
        global _op_timestamps

        _op_timestamps = [
            timestamp
            for timestamp in _op_timestamps
            if now - timestamp < _RATE_LIMIT_WINDOW
        ]

        if len(_op_timestamps) >= _MAX_OPS_PER_WINDOW:
            return (
                False,
                "Rate limit exceeded: maximum 10 operations per minute.",
            )

        _op_timestamps.append(now)

        return True, "Rate limit check passed."


# ---------------------------------------------------------------------
# Approval registration
# ---------------------------------------------------------------------

def register_pending_approval(
    case_id: str,
    action: str,
    message_id: str,
    target_queue: str,
    qmgr: str,
    requested_by: str = "orchestrator",
    details: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Register a pending approval request.

    This only creates an approval record.
    It does not perform any MQ operation.
    """

    request = {
        "case_id": case_id,
        "action": action,
        "message_id": message_id,
        "target_queue": target_queue,
        "qmgr": qmgr,
        "requested_by": requested_by,
        "status": "PENDING_APPROVAL",
        "timestamp": time.time(),
        "details": details or {},
    }

    with _lock:
        _pending_approvals[case_id] = request

    return request


def list_pending_approvals() -> list[dict[str, Any]]:
    """Return approval requests awaiting a decision."""

    with _lock:
        return [
            dict(request)
            for request in _pending_approvals.values()
            if request.get("status") == "PENDING_APPROVAL"
        ]


# ---------------------------------------------------------------------
# Approval decisions
# ---------------------------------------------------------------------

def decide_approval(
    case_id: str,
    decision: Literal["APPROVED", "REJECTED"],
    operator_id: str,
    reason: str = "",
) -> tuple[bool, str]:
    """
    Record an approval or rejection.

    WARNING:
    APPROVED means the decision was recorded.
    It does NOT mean the MQ action was executed.
    """

    if decision not in ("APPROVED", "REJECTED"):
        return False, "Invalid approval decision."

    if not operator_id.strip():
        return False, "Operator name is required for audit recording."

    with _lock:
        request = _pending_approvals.get(case_id)

        if not request:
            return False, f"No pending approval for case {case_id}."

        if request.get("status") != "PENDING_APPROVAL":
            return False, (
                f"Approval is already in state "
                f"{request.get('status')}."
            )

        request["status"] = decision
        request["decided_by"] = operator_id
        request["decision_reason"] = reason
        request["decision_timestamp"] = time.time()

        action = request["action"]
        message_id = request["message_id"]
        queue_name = request["target_queue"]

    # Audit outside the lock.
    try:
        approval_log.record(
            operator_id=operator_id,
            action=f"{decision}_{action}",
            message_id=message_id,
            notes=(
                f"{decision} recorded for case {case_id}, "
                f"queue {queue_name}. "
                f"Reason: {reason}. "
                f"No MQ execution was performed."
            ),
        )
    except Exception as exc:
        # Do not claim audit success if audit recording failed.
        return False, f"Approval decision recorded in memory, but audit failed: {exc}"

    if decision == "APPROVED":
        return True, (
            f"Approval decision recorded for case {case_id}. "
            "No MQ action was executed. "
            "Replay remains disabled."
        )

    return True, (
        f"Rejection recorded for case {case_id}. "
        "No MQ action was executed."
    )


# ---------------------------------------------------------------------
# Action guardrails
# ---------------------------------------------------------------------

READ_ONLY_ACTIONS = {
    "probe",
    "inspect",
    "dry_run",
    "triage",
    "browse",
    "analyze",
    "analyse",
    "refresh",
    "monitor",
}


def evaluate_action_guardrails(
    action: str,
    message_id: str,
    operator_id: str = "unknown",
) -> tuple[bool, str, str]:
    """
    Evaluate guardrails before action execution.

    Returns:
        (allowed, status, message)

    Status values:
        PASSED
        BLOCKED
        NEEDS_APPROVAL
    """

    normalized_action = (action or "").strip().lower()
    normalized_message_id = (message_id or "").strip()

    # ---------------------------------------------------------------
    # Read-only actions
    # ---------------------------------------------------------------

    if normalized_action in READ_ONLY_ACTIONS:
        return (
            True,
            "PASSED",
            "Read-only operation allowed. No MQ message was modified.",
        )

    # ---------------------------------------------------------------
    # Kill switch
    # ---------------------------------------------------------------

    if is_kill_switch_active():
        return (
            False,
            "BLOCKED",
            "Emergency kill switch is active. Action blocked.",
        )

    # ---------------------------------------------------------------
    # Rate limit
    # ---------------------------------------------------------------

    rate_ok, rate_message = check_rate_limit()

    if not rate_ok:
        return False, "BLOCKED", rate_message

    # ---------------------------------------------------------------
    # Message identity
    # ---------------------------------------------------------------

    if not normalized_message_id:
        return (
            False,
            "BLOCKED",
            "Message identity is missing. Cannot safely verify the message.",
        )

    # ---------------------------------------------------------------
    # Duplicate check
    # ---------------------------------------------------------------

    duplicate_status = duplicate_check.verify(normalized_message_id)

    if duplicate_status == "duplicate":
        return (
            False,
            "BLOCKED",
            "Message was previously marked processed. Action blocked.",
        )

    if duplicate_status == "inconclusive":
        return (
            False,
            "BLOCKED",
            "Duplicate verification failed. Action blocked.",
        )

    # ---------------------------------------------------------------
    # Live replay safety
    # ---------------------------------------------------------------

    if normalized_action in {"replay", "requeue", "putback"}:
        if not LIVE_REPLAY_ENABLED:
            return (
                False,
                "BLOCKED",
                "Live replay is disabled. "
                "The MQ adapter does not provide verified safe execution.",
            )

    # ---------------------------------------------------------------
    # Approval required
    # ---------------------------------------------------------------

    return (
        False,
        "NEEDS_APPROVAL",
        "Action requires operator approval and subsequent "
        "independent safety revalidation. "
        "Approval does not execute the MQ operation.",
    )
