
"""
mcp_tools.py

IBM MQ tool layer.

Read-only:
- Browse DLQ
- Probe destination
- Lookup MQ reason codes
- Correlate ACE logs

Simulation:
- Replay dry-run

Live replay:
- Explicitly disabled.
- Does not call PowerShell.
"""

from __future__ import annotations

import re
from typing import Any

import diagnosis
import Invoke_powershell_bridge
import shared_platform


class ScopeViolationError(Exception):
    """Raised when an operation exceeds its configured scope."""


# ---------------------------------------------------------------------
# Payload masking
# ---------------------------------------------------------------------

def mask_sensitive_payload(text: str) -> str:
    """Mask common sensitive information before displaying or analyzing."""

    if not text:
        return ""

    masked = text

    # Credit/debit card-like numbers
    masked = re.sub(
        r"\b(?:\d[ -]*?){13,16}\b",
        "[REDACTED_PAN]",
        masked,
    )

    # Bearer tokens
    masked = re.sub(
        r"(Bearer\s+)[A-Za-z0-9_\-\.]+",
        r"\1[REDACTED_TOKEN]",
        masked,
        flags=re.IGNORECASE,
    )

    # Password values
    masked = re.sub(
        r'(["\']?password["\']?\s*[:=]\s*["\'])([^"\']+)(["\'])',
        r"\1[REDACTED_PASSWORD]\3",
        masked,
        flags=re.IGNORECASE,
    )

    # API key / token values
    masked = re.sub(
        r'(["\']?(?:api[_-]?key|access[_-]?token|secret)["\']?\s*[:=]\s*["\'])([^"\']+)(["\'])',
        r"\1[REDACTED_SECRET]\3",
        masked,
        flags=re.IGNORECASE,
    )

    return masked


# ---------------------------------------------------------------------
# Read-only MQ browse
# ---------------------------------------------------------------------

def tool_mq_browse_dlq(
    qmgr: str,
    host: str,
    port: int,
    channel: str,
    dlq_name: str,
    user_id: str = "",
    password: str = "",
    max_messages: int = 50,
) -> dict[str, Any]:
    """Browse DLQ messages without removing them."""

    args = [
        "-Action", "Triage",
        "-TargetQMgr", qmgr,
        "-HostNameParam", host,
        "-PortParam", str(port),
        "-ChannelParam", channel,
        "-DlqParam", dlq_name,
        "-MaxMessages", str(max_messages),
    ]

    if user_id:
        args += ["-UserParam", user_id]

    if password:
        args += ["-PasswordParam", password]

    raw_result = Invoke_powershell_bridge.run_ps(args)

    if raw_result.get("success") and "messages" in raw_result:
        for message in raw_result["messages"]:
            payload = message.get("payloadText")

            if isinstance(payload, str):
                message["payloadText"] = mask_sensitive_payload(payload)

    return raw_result


# ---------------------------------------------------------------------
# Read-only destination probe
# ---------------------------------------------------------------------

def tool_mq_probe_queue(
    qmgr: str,
    host: str,
    port: int,
    channel: str,
    queue_name: str,
    user_id: str = "",
    password: str = "",
) -> dict[str, Any]:
    """
    Probe destination queue.

    A failed probe is not automatically classified as a missing queue.
    It may be caused by authorization, connectivity, timeout,
    or other MQ errors.
    """

    args = [
        "-Action", "TestConnection",
        "-TargetQMgr", qmgr,
        "-HostNameParam", host,
        "-PortParam", str(port),
        "-ChannelParam", channel,
        "-DlqParam", queue_name,
    ]

    if user_id:
        args += ["-UserParam", user_id]

    if password:
        args += ["-PasswordParam", password]

    result = Invoke_powershell_bridge.run_ps(args)

    if result.get("success"):
        return {
            "exists": True,
            "queue": queue_name,
            "qmgr": qmgr,
            "currentDepth": result.get("curDepth"),
            "status": "AVAILABLE",
            "evidence": "Probe returned success.",
        }

    return {
        "exists": None,
        "queue": queue_name,
        "qmgr": qmgr,
        "status": "UNVERIFIED",
        "error": result.get("error", "Probe failed."),
        "evidence": (
            "Probe failed. Queue absence, authorization failure, "
            "connectivity failure, and timeout have not been distinguished."
        ),
    }


# ---------------------------------------------------------------------
# ACE log correlation
# ---------------------------------------------------------------------

def tool_ace_log_correlate(
    msg_id: str,
    correl_id: str = "",
    timestamp: str = "",
) -> list[dict[str, Any]]:
    """Read-only ACE event correlation."""

    # Existing PowerShell adapter does not yet provide this connector.
    return []


# ---------------------------------------------------------------------
# MQ reason code knowledge
# ---------------------------------------------------------------------

def tool_lookup_reason_knowledge(
    reason_code: int,
) -> dict[str, Any]:
    """Look up technical MQ reason code information."""

    return diagnosis.enrich(reason_code)


# ---------------------------------------------------------------------
# Dry-run simulation
# ---------------------------------------------------------------------

def tool_mq_simulate_replay(
    qmgr: str,
    host: str,
    port: int,
    channel: str,
    dlq_name: str,
    target_msg_id: str,
    user_id: str = "",
    password: str = "",
) -> dict[str, Any]:
    """
    Dry-run only.

    Does not remove the DLQ message.
    Does not prove replay will succeed.
    """

    if not target_msg_id:
        return {
            "success": False,
            "status": "BLOCKED",
            "error": "A specific message ID is required.",
        }

    args = [
        "-Action", "Replay",
        "-TargetQMgr", qmgr,
        "-HostNameParam", host,
        "-PortParam", str(port),
        "-ChannelParam", channel,
        "-DlqParam", dlq_name,
        "-TargetMsgId", target_msg_id,
        "-DryRun:$true",
    ]

    if user_id:
        args += ["-UserParam", user_id]

    if password:
        args += ["-PasswordParam", password]

    result = Invoke_powershell_bridge.run_ps(args)

    # Make the outcome clear even if the PowerShell adapter
    # returns a generic success response.
    result["executionMode"] = "DRY_RUN"
    result["messageRemovedFromDLQ"] = False
    result["resolutionVerified"] = False

    return result


# ---------------------------------------------------------------------
# Live replay — DISABLED
# ---------------------------------------------------------------------

def tool_mq_execute_live_replay(
    qmgr: str,
    host: str,
    port: int,
    channel: str,
    dlq_name: str,
    target_msg_id: str,
    operator_id: str,
    user_id: str = "",
    password: str = "",
) -> dict[str, Any]:
    """
    Live replay is intentionally disabled.

    This function DOES NOT call PowerShell.
    It DOES NOT put messages on destination queues.
    It DOES NOT remove messages from the DLQ.

    A future implementation must include:
    - Reliable exact message identity.
    - Destination verification.
    - Duplicate protection.
    - Explicit authenticated approval.
    - Safe execution.
    - Destination outcome verification.
    - Exact DLQ message removal verification.
    """

    return {
        "success": False,
        "status": "REPLAY_DISABLED",
        "executionMode": "DISABLED",
        "message": (
            "Live replay is disabled. No MQ action was attempted. "
            "The current adapter does not support safe verified replay."
        ),
        "messageId": target_msg_id,
        "actionAttempted": False,
        "messageRemovedFromDLQ": False,
        "resolutionVerified": False,
    }


# ---------------------------------------------------------------------
# Shared tool registration
# ---------------------------------------------------------------------

for _tool in [
    tool_mq_browse_dlq,
    tool_mq_probe_queue,
    tool_ace_log_correlate,
    tool_lookup_reason_knowledge,
    tool_mq_simulate_replay,
    tool_mq_execute_live_replay,
]:
    shared_platform.register_tool(_tool.__name__, _tool)
