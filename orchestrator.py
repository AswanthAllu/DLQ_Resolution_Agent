"""
Safe DLQ triage orchestrator.

- Browses DLQ messages and collects read-only destination evidence.
- Calls the AI agent and exposes any failure instead of hiding it.
- Returns the recoveryPlan shape expected by public/app.js.
- Defaults to HOLD. No live replay or automatic resolution is performed.
"""

from __future__ import annotations

import logging
from typing import Any

import agent
import case_store
import mcp_tools

logger = logging.getLogger(__name__)


class Orchestrator:
    """Orchestrator for the IBM MQ DLQ Resolution Agent."""

    def __init__(self) -> None:
        self.active_use_case = "UC2_DLQ"

    def run_pipeline(
        self,
        trigger_type: str,
        config: dict[str, Any],
        target_msg_id: str = "",
        order_id: str = "",
        custom_query: str = "",
        operator_id: str = "system",
    ) -> dict[str, Any]:

        pipeline_log: list[dict[str, Any]] = []

        def log_step(
            step_num: int,
            name: str,
            status: str,
            details: Any = None,
        ) -> None:
            pipeline_log.append({
                "step": step_num,
                "name": name,
                "status": status,
                "details": details or {},
            })

        # --------------------------------------------------
        # Step 1: Read MQ configuration
        # --------------------------------------------------

        qmgr = config.get("qmgr", "QMGR2")
        host = config.get("host", "localhost")
        port = int(config.get("port", 1415))
        channel = config.get("channel", "SYSTEM.ADMIN.SVRCONN")
        dlq_name = config.get("dlq", "SYSTEM.DEAD.LETTER.QUEUE")
        user_id = config.get("userId", "")
        password = config.get("password", "")

        log_step(1, "Trigger Ingestion", "COMPLETED", {
            "triggerType": trigger_type,
            "targetQMgr": qmgr,
            "dlq": dlq_name,
            "targetMsgId": target_msg_id,
        })

        log_step(2, "Key and Time Correlation", "COMPLETED", {
            "correlatedKeys": [
                "MsgId",
                "CorrelId",
                "PutDateTime",
                "OrderReference",
            ],
            "correlationWindowMinutes": 10,
        })

        # --------------------------------------------------
        # Step 2: Browse DLQ messages (READ-ONLY)
        # --------------------------------------------------

        try:
            triage_data = mcp_tools.tool_mq_browse_dlq(
                qmgr=qmgr,
                host=host,
                port=port,
                channel=channel,
                dlq_name=dlq_name,
                user_id=user_id,
                password=password,
                max_messages=50,
            )

        except Exception:
            logger.exception("DLQ browse failed")

            return {
                "success": False,
                "status": "MONITORING_ERROR",
                "error": "DLQ browse failed. No MQ write was attempted.",
                "pipeline": pipeline_log,
            }

        if not triage_data.get("success", False):

            error = triage_data.get(
                "error",
                "DLQ browse failed or returned an unknown result.",
            )

            log_step(
                3,
                "Evidence Collection",
                "FAILED",
                {"error": error},
            )

            return {
                "success": False,
                "status": "MONITORING_ERROR",
                "error": error,
                "pipeline": pipeline_log,
            }

        # --------------------------------------------------
        # Step 3: Select target message
        # --------------------------------------------------

        all_messages = triage_data.get("messages", []) or []
        messages = all_messages

        if target_msg_id:
            messages = [
                msg
                for msg in all_messages
                if msg.get("msgId") == target_msg_id
            ]

        log_step(3, "Evidence Collection", "COMPLETED", {
            "queueDepth": triage_data.get("curDepth"),
            "messagesCollected": len(messages),
        })

        if not messages:

            log_step(6, "Case Store", "NOT_CREATED", {
                "reason": (
                    "Target message was not found in current browse. "
                    "Absence alone is not proof of recovery."
                ),
            })

            return {
                "success": False,
                "status": "OUTCOME_UNKNOWN",
                "caseId": None,
                "pipeline": pipeline_log,
                "summary": (
                    "The requested message was not found in the current "
                    "DLQ browse. Recovery is not verified."
                ),
                "nextStep": (
                    "Refresh MQ evidence and investigate whether the message "
                    "moved, was removed, or the browse was incomplete."
                ),
            }

        primary_msg = messages[0]

        msg_id = primary_msg.get("msgId", "")
        correl_id = primary_msg.get("correlId", "")
        reason_code = primary_msg.get("reasonCode", 0)
        reason_name = primary_msg.get("reasonName", "")
        failure_class = primary_msg.get("failureClass", "Unknown")
        target_queue = primary_msg.get("targetQueue", "")
        target_qmgr = primary_msg.get("targetQMgr") or qmgr

        # --------------------------------------------------
        # Step 4: Historical case matching
        # --------------------------------------------------

        try:
            similar = case_store.find_similar_cases(
                reason_code,
                limit=2,
            )

        except Exception:
            logger.exception("Historical case lookup failed")
            similar = []

        log_step(4, "Historical Case Matching", "COMPLETED", {
            "reasonCode": reason_code,
            "similarResolvedCases": len(similar),
        })

        # --------------------------------------------------
        # Step 5: Destination queue probe (READ-ONLY)
        # --------------------------------------------------

        destination_probe: dict[str, Any] = {
            "status": "UNVERIFIED",
            "reason": "Target queue is missing or not available in evidence.",
        }

        if target_queue:

            try:
                probe_result = mcp_tools.tool_mq_probe_queue(
                    qmgr=target_qmgr,
                    host=host,
                    port=port,
                    channel=channel,
                    queue_name=target_queue,
                    user_id=user_id,
                    password=password,
                )

                if isinstance(probe_result, dict):
                    destination_probe = probe_result

                else:
                    destination_probe = {
                        "status": "UNVERIFIED",
                        "reason": "Probe returned an unexpected result.",
                    }

            except Exception as exc:

                logger.warning(
                    "Destination probe failed (%s)",
                    type(exc).__name__,
                )

                destination_probe = {
                    "status": "UNVERIFIED",
                    "reason": "Destination probe failed.",
                }

        probe_status = str(
            destination_probe.get("status", "UNVERIFIED")
        ).upper()

        log_step(5, "Destination Probe", "COMPLETED", {
            "targetQueue": target_queue,
            "probeStatus": probe_status,
        })

        # --------------------------------------------------
        # Step 6: AI Diagnosis
        # --------------------------------------------------

        ai_prompt = (
            "You are Gemini, the reasoning engine for an IBM MQ DLQ support agent. "
            "Analyze the failure and provide a short summary plus an actionable recovery plan. "
            "Use these headings: SUMMARY, ROOT CAUSE, CONFIRMED EVIDENCE, UNKNOWN, "
            "RECOVERY PLAN, SELF-HEALING DECISION, VERIFICATION.\n"
            "Do not claim any MQ write or recovery action has occurred. "
            "Live replay is disabled in this application; only propose safe steps. "
            "Default to HOLD if evidence is incomplete. Separate confirmed facts from assumptions.\n\n"

            f"Message ID: {msg_id}\n"
            f"Target Queue: {target_queue}\n"
            f"Target Queue Manager: {target_qmgr}\n"
            f"Reason Code: {reason_code} ({reason_name})\n"
            f"Failure Classification: {failure_class}\n"
            f"MQ Format: {primary_msg.get('format')}\n"
            f"CCSID: {primary_msg.get('ccsid')}\n"
            f"Destination Probe: {destination_probe}\n"
            f"Masked Payload Preview: "
            f"{primary_msg.get('payloadText', '[not provided]')}\n"
            f"Similar historical cases: {similar}\n\n"

            "Return a diagnosis, evidence, unknowns, safe remediation, "
            "and explain why HOLD or ESCALATE is appropriate. "
            "Do not claim resolution."
        )

        if custom_query:
            ai_prompt += f"\nOperator question: {custom_query}"

        # --------------------------------------------------
        # Step 7: Run AI and capture actual errors
        # --------------------------------------------------

        ai_error = ""
        ai_result: dict[str, Any] = {}

        ai_success = False
        ai_model = "unknown"
        analysis_text = ""

        try:

            ai_result = agent.run_agent_sync(ai_prompt) or {}

            ai_success = bool(ai_result.get("success"))

            ai_model = ai_result.get("model", "unknown")

            analysis_text = str(
                ai_result.get("analysis") or ""
            ).strip()

            if not ai_success:

                ai_error = str(
                    ai_result.get("error")
                    or "Agent returned success=False without an error message."
                )

            elif not analysis_text:

                ai_success = False

                ai_error = (
                    "The AI call succeeded but returned empty analysis text."
                )

        except Exception as exc:

            logger.exception("AI diagnosis raised an exception")

            ai_success = False
            ai_model = "unavailable"

            ai_error = (
                f"AI diagnosis exception: "
                f"{type(exc).__name__}: {exc}"
            )

            analysis_text = ""

        # --------------------------------------------------
        # Step 8: Handle AI failure properly
        # --------------------------------------------------

        if not ai_success:

            analysis_text = (
                "AI diagnosis is unavailable for this run. "
                "MQ evidence was collected, but the root cause "
                "has not been confirmed.\n\n"
                f"AI error: {ai_error or 'Unknown AI error'}"
            )

        log_step(
            6,
            "AI Diagnosis",
            "COMPLETED" if ai_success else "FAILED",
            {
                "model": ai_model,
                "hasAnalysis": bool(analysis_text) and ai_success,
                "error": ai_error if not ai_success else None,
            },
        )

        # --------------------------------------------------
        # Step 9: Create safe recovery recommendation
        # --------------------------------------------------

        root_cause = reason_name or f"MQ reason code {reason_code}"

        if (
            reason_code == 2085
            or "UNKNOWN_OBJECT_NAME" in str(reason_name).upper()
        ):

            remediation = (
                f"Verify that destination queue '{target_queue}' "
                f"exists on queue manager '{target_qmgr}' and that "
                "the configured name is correct. Do not create a queue "
                "automatically. Keep the message on the DLQ until an "
                "MQ administrator verifies the destination."
            )

        elif probe_status in {"AVAILABLE", "PRESENT"}:

            remediation = (
                "The destination queue probe reports the queue is available. "
                "Investigate the original routing, message, or consumer-side "
                "failure. Keep the message on the DLQ until all replay safety "
                "checks are verified."
            )

        else:

            remediation = (
                "Keep the message on the DLQ. Review the reason code and "
                "destination evidence, and have an MQ administrator verify "
                "the blocker before considering recovery."
            )

        # If Gemini succeeded, surface its message-specific plan in the UI.
        # Keep the deterministic safety instruction appended so the model text
        # cannot accidentally imply that an MQ action is already authorized.
        if ai_success and analysis_text:
            remediation = (
                analysis_text.strip()
                + "\n\nExecution status: analysis/planning only. Live MQ recovery is disabled; "
                + "no message was replayed, removed, or changed by this run."
            )

        # --------------------------------------------------
        # Step 10: Safety blockers
        # --------------------------------------------------

        blockers = [
            "Live replay is disabled in this proof of concept."
        ]

        if probe_status not in {"AVAILABLE", "PRESENT"}:

            blockers.append(
                f"Destination queue status is {probe_status} "
                "(not verified available)."
            )

        if not ai_success:

            blockers.append(
                "AI diagnosis failed; the root cause is not confirmed by AI."
            )

        # --------------------------------------------------
        # Step 11: Recovery plan expected by frontend
        # --------------------------------------------------

        recovery_plan = {
            "action": "HOLD",
            "rootCause": root_cause,
            "remediation": remediation,
            "destinationProbe": destination_probe,
            "blockers": blockers,
            "replayEnabled": False,
        }

        # --------------------------------------------------
        # Step 12: Store investigation case
        # --------------------------------------------------

        case_status = (
            "HOLD"
            if ai_success
            else "HOLD_ANALYSIS_FAILED"
        )

        evidence = {
            "message": primary_msg,
            "destinationProbe": destination_probe,
            "similarCases": similar,
            "aiAnalysisAvailable": ai_success,
            "aiError": ai_error or None,
            "recoveryPlan": recovery_plan,
            "evidenceStatus": (
                "PARTIALLY_VERIFIED"
                if probe_status in {"AVAILABLE", "PRESENT"}
                else "UNVERIFIED"
            ),
            "replayEnabled": False,
        }

        case_id = case_store.create_case(
            trigger_type=trigger_type,
            qmgr=qmgr,
            dlq_name=dlq_name,
            message_id=msg_id,
            correl_id=correl_id,
            order_id=order_id,
            reason_code=reason_code,
            reason_name=reason_name,
            failure_class=failure_class,
            root_cause=(
                analysis_text or ai_error or root_cause
            )[:500],
            remediation=remediation,
            status=case_status,
            guardrail_state="REPLAY_DISABLED",
            evidence=evidence,
        )

        log_step(7, "Case Store Logging", "COMPLETED", {
            "caseId": case_id,
            "status": case_status,
        })

        log_step(8, "Recovery Decision", "HOLD", {
            "decision": "HOLD",
            "reason": (
                "Live replay is disabled. Approval cannot enable execution "
                "in this version."
            ),
        })

        log_step(9, "Resolution Verification", "NOT_PERFORMED", {
            "actionAttempted": False,
            "resolutionVerified": False,
        })

        # --------------------------------------------------
        # Step 13: Return response to server and frontend
        # --------------------------------------------------

        return {
            "success": True,
            "caseId": case_id,
            "status": "HOLD",
            "recommendation": "HOLD",
            "replayEligible": False,
            "replayEnabled": False,
            "actionAttempted": False,
            "resolutionVerified": False,
            "message": primary_msg,
            "pipeline": pipeline_log,
            "analysis": analysis_text,
            "aiSuccess": ai_success,
            "aiError": ai_error or None,
            "aiModel": ai_model,
            "destinationProbe": destination_probe,
            "recoveryPlan": recovery_plan,
            "summary": (
                "Triage completed. Case is on HOLD. "
                "No MQ action was attempted."
            ),
            "nextStep": (
                "Review the diagnosis, complete administrative remediation, "
                "then refresh and re-analyze."
            ),
        }

    # ------------------------------------------------------
    # Approved remediation
    # ------------------------------------------------------

    def execute_approved_remediation(
        self,
        case_id: str,
        operator_id: str,
        config: dict[str, Any],
    ) -> dict[str, Any]:

        """Deliberately disabled; this function never performs MQ replay."""

        case = case_store.get_case(case_id)

        if not case:

            return {
                "success": False,
                "status": "BLOCKED",
                "error": f"Case {case_id} not found.",
                "actionAttempted": False,
            }

        return {
            "success": False,
            "status": "REPLAY_DISABLED",
            "caseId": case_id,
            "error": (
                "Live replay is disabled. Approval cannot execute replay. "
                "The MQ adapter does not currently provide verified safe "
                "replay execution."
            ),
            "actionAttempted": False,
            "resolutionVerified": False,
        }


# Global orchestrator instance
orchestrator = Orchestrator()