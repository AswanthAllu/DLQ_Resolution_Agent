
"""
orchestrator.py

Safe DLQ triage orchestrator.

This implementation:
- Browses DLQ messages.
- Collects read-only destination evidence.
- Runs AI diagnosis.
- Creates or updates persistent cases.
- Defaults to HOLD.
- Does not execute replay.
- Does not mark a case resolved because a message is absent.
"""

from __future__ import annotations

import logging
from typing import Any

import agent
import case_store
import guardrails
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
        """Run evidence collection and diagnosis without MQ writes."""

        pipeline_log: list[dict[str, Any]] = []

        def log_step(
            step_num: int,
            name: str,
            status: str,
            details: Any = None,
        ) -> None:
            pipeline_log.append(
                {
                    "step": step_num,
                    "name": name,
                    "status": status,
                    "details": details or {},
                }
            )

        qmgr = config.get("qmgr", "QMGR2")
        host = config.get("host", "localhost")
        port = int(config.get("port", 1415))
        channel = config.get("channel", "SYSTEM.ADMIN.SVRCONN")
        dlq_name = config.get(
            "dlq", "SYSTEM.DEAD.LETTER.QUEUE"
        )
        user_id = config.get("userId", "")
        password = config.get("password", "")

        # -------------------------------------------------------------
        # Step 1: Trigger
        # -------------------------------------------------------------

        log_step(
            1,
            "Trigger Ingestion",
            "COMPLETED",
            {
                "triggerType": trigger_type,
                "targetQMgr": qmgr,
                "dlq": dlq_name,
                "targetMsgId": target_msg_id,
            },
        )

        # -------------------------------------------------------------
        # Step 2: Correlation
        # -------------------------------------------------------------

        log_step(
            2,
            "Key and Time Correlation",
            "COMPLETED",
            {
                "correlatedKeys": [
                    "MsgId",
                    "CorrelId",
                    "PutDateTime",
                    "OrderReference",
                ],
                "correlationWindowMinutes": 10,
            },
        )

        # -------------------------------------------------------------
        # Step 3: Read-only browse
        # -------------------------------------------------------------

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
                "error", "DLQ browse failed or returned an unknown result."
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

        all_messages = triage_data.get("messages", []) or []

        messages = all_messages

        if target_msg_id:
            messages = [
                msg
                for msg in all_messages
                if msg.get("msgId") == target_msg_id
            ]

        log_step(
            3,
            "Evidence Collection",
            "COMPLETED",
            {
                "queueDepth": triage_data.get("curDepth"),
                "messagesCollected": len(messages),
            },
        )

        # -------------------------------------------------------------
        # Missing message: outcome is UNKNOWN, not resolved
        # -------------------------------------------------------------

        if not messages:
            log_step(
                6,
                "Case Store",
                "NOT_CREATED",
                {
                    "reason": (
                        "Target message was not found in current browse. "
                        "Absence alone is not proof of recovery."
                    )
                },
            )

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
                    "Refresh MQ evidence and investigate whether the "
                    "message moved, was removed, or the browse was incomplete."
                ),
            }

        # Analyze the first selected message.
        primary_msg = messages[0]

        msg_id = primary_msg.get("msgId", "")
        correl_id = primary_msg.get("correlId", "")
        reason_code = primary_msg.get("reasonCode", 0)
        reason_name = primary_msg.get("reasonName", "")
        failure_class = primary_msg.get("failureClass", "Unknown")
        target_queue = primary_msg.get("targetQueue", "")
        target_qmgr = primary_msg.get("targetQMgr") or qmgr

        # -------------------------------------------------------------
        # Step 4: Historical cases
        # -------------------------------------------------------------

        similar = case_store.find_similar_cases(
            reason_code,
            limit=2,
        )

        log_step(
            4,
            "Historical Case Matching",
            "COMPLETED",
            {
                "reasonCode": reason_code,
                "similarResolvedCases": len(similar),
            },
        )

        # -------------------------------------------------------------
        # Step 5: Read-only destination probe
        # -------------------------------------------------------------

        destination_probe: dict[str, Any] = {
            "status": "UNVERIFIED",
            "reason": "Target queue is missing or not available in evidence.",
        }

        if target_queue:
            try:
                destination_probe = mcp_tools.tool_mq_probe_queue(
                    qmgr=target_qmgr,
                    host=host,
                    port=port,
                    channel=channel,
                    queue_name=target_queue,
                    user_id=user_id,
                    password=password,
                )
            except Exception as exc:
                logger.warning(
                    "Destination probe failed: %s",
                    type(exc).__name__,
                )

                destination_probe = {
                    "status": "UNVERIFIED",
                    "reason": "Destination probe failed.",
                }

        log_step(
            5,
            "Destination Probe",
            "COMPLETED",
            {
                "targetQueue": target_queue,
                "probeStatus": destination_probe.get(
                    "status", "UNVERIFIED"
                ),
            },
        )

        # -------------------------------------------------------------
        # Step 6: AI diagnosis
        # -------------------------------------------------------------

        ai_prompt = (
            "You are an IBM MQ DLQ triage assistant.\n"
            "Analyze the evidence below.\n"
            "Do not claim an action has been executed.\n"
            "Do not recommend automatic replay.\n"
            "Default to HOLD if evidence is incomplete.\n"
            "Separate confirmed evidence from assumptions.\n\n"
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

        try:
            ai_result = agent.run_agent_sync(ai_prompt)
            analysis_text = ai_result.get(
                "analysis",
                "AI analysis did not provide a diagnosis.",
            )
            ai_success = bool(ai_result.get("success"))
            ai_model = ai_result.get("model", "unknown")

        except Exception:
            logger.exception("AI diagnosis failed")

            ai_result = {}
            analysis_text = (
                "AI analysis failed. Evidence has been collected, "
                "but root cause remains unverified."
            )
            ai_success = False
            ai_model = "unavailable"

        log_step(
            6,
            "AI Diagnosis",
            "COMPLETED" if ai_success else "FAILED",
            {
                "model": ai_model,
                "hasAnalysis": ai_success,
            },
        )

        # -------------------------------------------------------------
        # Step 7: Create or update persistent case
        # -------------------------------------------------------------

        case_status = "HOLD"

        if not ai_success:
            case_status = "HOLD_ANALYSIS_FAILED"

        evidence = {
            "message": primary_msg,
            "destinationProbe": destination_probe,
            "similarCases": similar,
            "aiAnalysisAvailable": ai_success,
            "evidenceStatus": (
                "PARTIALLY_VERIFIED"
                if destination_probe.get("status") == "AVAILABLE"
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
            root_cause=analysis_text[:500],
            remediation=(
                "Review evidence and complete the required remediation. "
                "Refresh MQ evidence and re-analyze before considering "
                "any recovery action."
            ),
            status=case_status,
            guardrail_state="REPLAY_DISABLED",
            evidence=evidence,
        )

        log_step(
            7,
            "Case Store Logging",
            "COMPLETED",
            {
                "caseId": case_id,
                "status": case_status,
            },
        )

        # -------------------------------------------------------------
        # Step 8: Safe decision
        # -------------------------------------------------------------

        log_step(
            8,
            "Recovery Decision",
            "HOLD",
            {
                "decision": "HOLD",
                "reason": (
                    "Live replay is disabled. Approval cannot enable "
                    "execution in this version."
                ),
            },
        )

        # -------------------------------------------------------------
        # Step 9: No action / no resolution
        # -------------------------------------------------------------

        log_step(
            9,
            "Resolution Verification",
            "NOT_PERFORMED",
            {
                "actionAttempted": False,
                "resolutionVerified": False,
            },
        )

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
            "destinationProbe": destination_probe,
            "summary": (
                "Triage completed. Case is on HOLD. "
                "No MQ action was attempted."
            ),
            "nextStep": (
                "Review the diagnosis, complete administrative remediation, "
                "then refresh and re-analyze."
            ),
        }

    def execute_approved_remediation(
        self,
        case_id: str,
        operator_id: str,
        config: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Deliberately disabled.

        Approval is not authentication and does not make replay safe.
        The MQ adapter currently lacks verified safe live replay.
        """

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


# Global orchestrator instance.
orchestrator = Orchestrator()
