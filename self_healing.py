"""Deterministic, fail-closed recovery planning for DLQ messages.

The agent may investigate and propose recovery, but this module is the policy
boundary. It never treats approval alone as sufficient to replay a message.
"""

from __future__ import annotations

from typing import Any

import diagnosis
import duplicate_check


LIVE_REPLAY_ENABLED = False


def build_recovery_plan(message: dict[str, Any], destination_probe: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return an evidence-based recovery plan and explicit blockers."""
    reason_code = int(message.get("reasonCode") or 0)
    known = diagnosis.enrich(reason_code)
    failure_class = message.get("failureClass") or known.get("class", "Unknown")
    has_dlh = bool(message.get("hasDlh"))
    probe = destination_probe or {"status": "NOT_CHECKED"}
    blockers: list[str] = []

    if not has_dlh:
        action = "ESCALATE"
        blockers.append("MQDLH is missing; the original destination and failure reason are unknown.")
    elif failure_class in {"Data", "Poison"}:
        action = "ESCALATE"
        blockers.append("Payload or poison-message risk requires application-level review.")
    elif failure_class == "Configuration":
        if has_dlh and probe.get("exists") and probe.get("status") == "AVAILABLE":
            action = "REPLAY_CANDIDATE"
            blockers.append("The destination is currently available; confirm the original configuration issue is corrected before replay.")
        else:
            action = "HOLD"
            blockers.append("A configuration change must be completed and destination availability verified before replay.")
    elif failure_class == "Transient":
        action = "REPLAY_CANDIDATE" if probe.get("exists") else "HOLD"
        if not probe.get("exists"):
            blockers.append("Destination queue availability has not been confirmed.")
    else:
        action = "HOLD"
        blockers.append("Failure type is unknown; automated retry is not safe.")

    duplicate_status = duplicate_check.verify(str(message.get("msgId") or ""))
    if duplicate_status != "unique":
        blockers.append(f"Duplicate check is {duplicate_status}; replay must remain blocked.")
    else:
        # The local ledger is only a secondary guard, not proof from the
        # downstream business system.
        blockers.append("Duplicate check is only against the local replay ledger; trusted downstream evidence is unavailable.")
    if not LIVE_REPLAY_ENABLED:
        blockers.append("Live replay is disabled: the MQ adapter does not provide atomic transactional replay and outcome verification.")
    if probe.get("status") != "AVAILABLE":
        blockers.append("Destination queue health has not been confirmed.")
    blockers.append("Authenticated operator identity and downstream service health are not integrated.")
    remediation = known.get("remediation") or known.get("description") or "Inspect the MQ reason code and associated runbook."
    return {
        "action": action,
        "failureClass": failure_class,
        "reasonCode": reason_code,
        "rootCause": known.get("desc", f"MQ reason code {reason_code} requires investigation."),
        "remediation": remediation,
        "runbook": known.get("runbook"),
        "destinationProbe": probe,
        "duplicateStatus": duplicate_status,
        "blockers": blockers,
        "approvalRequired": action == "REPLAY_CANDIDATE",
        "executable": LIVE_REPLAY_ENABLED and not blockers,
        "liveActionPerformed": False,
    }
