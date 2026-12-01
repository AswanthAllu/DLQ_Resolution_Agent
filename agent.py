
"""IBM MQ & ACE Dead Letter Queue (DLQ) Resolution Agent.

Agent definition, tools, and runner execution using Google ADK.
Configuration is read from config.json via config_loader.
Includes Gemini retry and secondary-model fallback.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Bootstrap: load .env then config.json
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent
ENV_PATH = ROOT / ".env"
SCRIPT_PATH = ROOT / "Invoke-DlqTriage.ps1"


def _bootstrap_env() -> None:
    """Load credentials from .env without overriding existing environment values."""
    if not ENV_PATH.exists():
        return

    try:
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()

            if not line or line.startswith("#") or "=" not in line:
                continue

            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip()

            if key and value and key not in os.environ:
                os.environ[key] = value

        if "GOOGLE_API_KEY" in os.environ and "GEMINI_API_KEY" not in os.environ:
            os.environ["GEMINI_API_KEY"] = os.environ["GOOGLE_API_KEY"]

        elif "GEMINI_API_KEY" in os.environ and "GOOGLE_API_KEY" not in os.environ:
            os.environ["GOOGLE_API_KEY"] = os.environ["GEMINI_API_KEY"]

    except Exception as exc:
        print(f"[agent.py] Warning: Failed to load .env: {exc}")


_bootstrap_env()

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

import config_loader
import diagnosis
import duplicate_check
import approval_log
import shared_platform

_agent_cfg = config_loader.agent()

MODEL_NAME = (
    os.environ.get("GEMINI_MODEL")
    or _agent_cfg.get("model", "gemini-3.5-flash")
)

# Optional secondary model configured in config.json
FALLBACK_MODEL = (
    os.environ.get("GEMINI_FALLBACK_MODEL")
    or _agent_cfg.get("fallbackModel", "")
)

TIMEOUT_SECONDS = max(
    5,
    int(_agent_cfg.get("timeoutSeconds", 45)),
)

# Retry settings
MAX_RETRIES = max(
    1,
    int(_agent_cfg.get("maxRetries", 2)),
)

RETRY_DELAY_SECONDS = max(
    1,
    int(_agent_cfg.get("retryDelaySeconds", 2)),
)

# ---------------------------------------------------------------------------
# Google ADK imports
# ---------------------------------------------------------------------------

from google.adk.agents import Agent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai.types import Content, Part

from agent_instructions import SYSTEM_INSTRUCTION

# ---------------------------------------------------------------------------
# PowerShell helper
# ---------------------------------------------------------------------------


def _run_powershell(args: list[str]) -> dict[str, Any]:
    """Execute Invoke-DlqTriage.ps1 and return parsed JSON."""

    command = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(SCRIPT_PATH),
        *args,
        "-AsJson",
    ]

    try:
        result = subprocess.run(
            command,
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )

        raw = result.stdout.strip()

        if not raw and result.stderr:
            return {
                "success": False,
                "error": result.stderr.strip(),
            }

        try:
            return json.loads(raw)

        except (json.JSONDecodeError, TypeError):
            return {
                "success": False,
                "error": raw or result.stderr.strip() or "Unknown PowerShell failure",
            }

    except Exception as exc:
        return {
            "success": False,
            "error": str(exc),
        }


# ---------------------------------------------------------------------------
# ADK Tool: get_dlq_messages
# ---------------------------------------------------------------------------


def get_dlq_messages(
    qmgr: str,
    host: str,
    port: int,
    channel: str,
    dlq_name: str = "SYSTEM.DEAD.LETTER.QUEUE",
    user_id: str = "",
    password: str = "",
) -> str:
    """Fetch and triage messages from the Dead Letter Queue.

    Inspects MQMD, MQDLH, destination, reason code, and payload preview.
    """

    args = [
        "-Action", "Triage",
        "-TargetQMgr", qmgr,
        "-HostNameParam", host,
        "-PortParam", str(port),
        "-ChannelParam", channel,
        "-DlqParam", dlq_name,
    ]

    if user_id:
        args += ["-UserParam", user_id]

    if password:
        args += ["-PasswordParam", password]

    result = _run_powershell(args)

    return json.dumps(result, indent=2)


# ---------------------------------------------------------------------------
# ADK Tool: test_mq_connection
# ---------------------------------------------------------------------------


def test_mq_connection(
    qmgr: str,
    host: str,
    port: int,
    channel: str,
    dlq_name: str = "SYSTEM.DEAD.LETTER.QUEUE",
    user_id: str = "",
    password: str = "",
) -> str:
    """Test connectivity to the Queue Manager and inspect DLQ depth."""

    args = [
        "-Action", "TestConnection",
        "-TargetQMgr", qmgr,
        "-HostNameParam", host,
        "-PortParam", str(port),
        "-ChannelParam", channel,
        "-DlqParam", dlq_name,
    ]

    if user_id:
        args += ["-UserParam", user_id]

    if password:
        args += ["-PasswordParam", password]

    result = _run_powershell(args)

    return json.dumps(result, indent=2)


# ---------------------------------------------------------------------------
# ADK Tool: lookup_mq_reason_code
# ---------------------------------------------------------------------------


def lookup_mq_reason_code(reason_code: int) -> str:
    """Look up MQ reason-code information and remediation."""

    return diagnosis.enrich_json(reason_code)


# ---------------------------------------------------------------------------
# ADK Tool: replay_message_dry_run
# ---------------------------------------------------------------------------


def replay_message_dry_run(
    qmgr: str,
    host: str,
    port: int,
    channel: str,
    dlq_name: str,
    target_msg_id: str,
    operator_id: str = "unknown",
) -> str:
    """Simulate replay without modifying MQ messages."""

    # Duplicate protection
    duplicate_status = duplicate_check.verify(target_msg_id)

    if duplicate_status == "duplicate":
        return json.dumps({
            "success": False,
            "duplicateStatus": "duplicate",
            "error": (
                f"Message ID {target_msg_id} has already been processed. "
                "Duplicate replay blocked."
            ),
        }, indent=2)

    if duplicate_status == "inconclusive":
        return json.dumps({
            "success": False,
            "duplicateStatus": "inconclusive",
            "error": (
                "Message ID is empty or unverifiable. "
                "Replay blocked per safety policy."
            ),
        }, indent=2)

    # Record the requested operation
    approval_log.record(
        operator_id,
        "replay_dry_run",
        target_msg_id,
        f"qmgr={qmgr} dlq={dlq_name}",
    )

    # Dry-run PowerShell operation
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

    result = _run_powershell(args)
    result["duplicateStatus"] = duplicate_status

    return json.dumps(result, indent=2)


# ---------------------------------------------------------------------------
# act() — guarded replay entrypoint
# ---------------------------------------------------------------------------


def act(
    qmgr: str,
    host: str,
    port: int,
    channel: str,
    dlq_name: str,
    target_msg_id: str,
    operator_id: str,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Safe replay controller.

    Live replay remains disabled in this version.
    """

    duplicate_status = duplicate_check.verify(target_msg_id)

    if duplicate_status in ("duplicate", "inconclusive"):
        return {
            "success": False,
            "duplicateStatus": duplicate_status,
            "error": (
                "Duplicate detected — replay blocked."
                if duplicate_status == "duplicate"
                else "Message ID inconclusive — replay blocked per safety policy."
            ),
        }

    action_label = "replay_dry_run" if dry_run else "replay_live"

    approval_log.record(
        operator_id,
        action_label,
        target_msg_id,
        f"qmgr={qmgr} dlq={dlq_name}",
    )

    # Always perform dry-run first
    dry_result = json.loads(
        replay_message_dry_run(
            qmgr,
            host,
            port,
            channel,
            dlq_name,
            target_msg_id,
            operator_id,
        )
    )

    if not dry_result.get("success"):
        return {
            **dry_result,
            "stage": "dry_run_failed",
        }

    if dry_run:
        return {
            **dry_result,
            "stage": "dry_run_passed",
            "liveReplayEnabled": False,
        }

    # Live replay is deliberately disabled
    return {
        "success": False,
        "stage": "live_replay_blocked",
        "error": (
            "Live replay is disabled. Enable only after transactional "
            "syncpoint safety, downstream health integration, and "
            "authenticated approval are validated."
        ),
        "duplicateStatus": duplicate_status,
    }


# ---------------------------------------------------------------------------
# Shared-platform tool registration
# ---------------------------------------------------------------------------

TOOLS = [
    get_dlq_messages,
    test_mq_connection,
    lookup_mq_reason_code,
    replay_message_dry_run,
]

for tool in TOOLS:
    shared_platform.register_tool(tool.__name__, tool)


# ---------------------------------------------------------------------------
# Agent factory — allows using different Gemini models
# ---------------------------------------------------------------------------


def _build_agent(model_name: str) -> Agent:
    """Build an ADK Agent using the requested Gemini model."""

    return Agent(
        name="dlq_resolution_agent",
        description=(
            "AI Agent that analyzes IBM MQ & ACE Dead Letter Queue messages, "
            "diagnoses root causes, and generates actionable remediations."
        ),
        model=model_name,
        instruction=SYSTEM_INSTRUCTION,
        tools=TOOLS,
    )


# Primary agent
dlq_agent = _build_agent(MODEL_NAME)

# ---------------------------------------------------------------------------
# Execution engine
# ---------------------------------------------------------------------------

_SHARED_SESSION_SERVICE = InMemorySessionService()


async def _execute_agent_async(
    prompt: str,
    user_id: str = "dlq_operator",
    session_id: str | None = None,
    model_name: str = MODEL_NAME,
) -> str:
    """Run ADK agent asynchronously."""

    agent_instance = _build_agent(model_name)

    runner = Runner(
        agent=agent_instance,
        app_name="dlq_resolution_console",
        session_service=_SHARED_SESSION_SERVICE,
    )

    if not session_id:
        session = await _SHARED_SESSION_SERVICE.create_session(
            app_name="dlq_resolution_console",
            user_id=user_id,
        )
        session_id = session.id

    new_message = Content(
        role="user",
        parts=[Part.from_text(text=prompt)],
    )

    text_chunks: list[str] = []

    async for event in runner.run_async(
        user_id=user_id,
        session_id=session_id,
        new_message=new_message,
    ):
        if (
            event.is_final_response()
            and event.content
            and event.content.parts
        ):
            for part in event.content.parts:
                if hasattr(part, "text") and part.text:
                    text_chunks.append(part.text)

    output = "".join(text_chunks).strip()

    return output or "The agent analyzed the request but produced an empty response."


# ---------------------------------------------------------------------------
# Streaming execution — primary model
# ---------------------------------------------------------------------------


async def run_agent_stream_async(
    prompt: str,
    user_id: str = "dlq_operator",
    session_id: str | None = None,
):
    """Stream the agent response using the primary Gemini model."""

    runner = Runner(
        agent=dlq_agent,
        app_name="dlq_resolution_console",
        session_service=_SHARED_SESSION_SERVICE,
    )

    if not session_id:
        session = await _SHARED_SESSION_SERVICE.create_session(
            app_name="dlq_resolution_console",
            user_id=user_id,
        )
        session_id = session.id

    new_message = Content(
        role="user",
        parts=[Part.from_text(text=prompt)],
    )

    async for event in runner.run_async(
        user_id=user_id,
        session_id=session_id,
        new_message=new_message,
    ):
        # Stream tool-call status
        if hasattr(event, "tool_calls") and event.tool_calls:
            for tool_call in event.tool_calls:
                function_name = (
                    getattr(tool_call, "name", "")
                    or getattr(
                        getattr(tool_call, "function", None),
                        "name",
                        "",
                    )
                )

                if function_name:
                    yield (
                        f"\n*[Agent calling tool: "
                        f"`{function_name}`...]*\n"
                    )

        # Stream text
        if event.content and event.content.parts:
            for part in event.content.parts:
                if hasattr(part, "text") and part.text:
                    yield part.text


# ---------------------------------------------------------------------------
# Gemini error classification
# ---------------------------------------------------------------------------


def _is_retryable_error(error: Exception) -> bool:
    """Identify temporary Gemini errors that are safe to retry."""

    message = str(error).upper()

    retryable_markers = [
        "503",
        "UNAVAILABLE",
        "TEMPORARY",
        "INTERNAL SERVER ERROR",
        "500",
        "502",
        "504",
        "429",
        "RESOURCE_EXHAUSTED",
        "CONNECTION RESET",
        "CONNECTION ERROR",
        "TIMED OUT",
        "TIMEOUT",
    ]

    return any(marker in message for marker in retryable_markers)


def _format_gemini_error(error: Exception) -> str:
    """Convert Gemini errors into readable messages."""

    message = str(error)
    upper_message = message.upper()

    if "503" in upper_message or "UNAVAILABLE" in upper_message:
        return "Gemini service returned 503 UNAVAILABLE (temporary model overload)."

    if "RESOURCE_EXHAUSTED" in upper_message or "429" in upper_message:
        return "Gemini API quota/rate limit reached."

    if "API_KEY_INVALID" in upper_message or "INVALID API KEY" in upper_message:
        return "The configured Gemini API key is invalid."

    if "403" in upper_message or "PERMISSION_DENIED" in upper_message:
        return "Gemini API permission denied. Check API key and model access."

    if "404" in upper_message or "NOT_FOUND" in upper_message:
        return "Gemini model not found or unavailable for this API key."

    return message


# ---------------------------------------------------------------------------
# Gemini retry and model fallback
# ---------------------------------------------------------------------------


async def _run_model_with_retry(
    prompt: str,
    model_name: str,
) -> str:
    """Run one model with limited retry attempts."""

    last_error: Exception | None = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            print(
                f"[DLQ Agent] Model={model_name} "
                f"Attempt={attempt}/{MAX_RETRIES}"
            )

            result = await asyncio.wait_for(
                _execute_agent_async(
                    prompt=prompt,
                    model_name=model_name,
                ),
                timeout=TIMEOUT_SECONDS,
            )

            if result and result.strip():
                return result.strip()

            raise RuntimeError("Gemini returned an empty response.")

        except Exception as exc:
            last_error = exc

            print(
                f"[DLQ Agent] {model_name} attempt {attempt} failed: "
                f"{_format_gemini_error(exc)}"
            )

            # Retry only temporary errors
            if not _is_retryable_error(exc):
                break

            # No need to wait after the final attempt
            if attempt < MAX_RETRIES:
                delay = RETRY_DELAY_SECONDS * attempt

                print(
                    f"[DLQ Agent] Retrying {model_name} "
                    f"in {delay} seconds..."
                )

                await asyncio.sleep(delay)

    if last_error:
        raise last_error

    raise RuntimeError(f"Model {model_name} failed without an error.")


async def _run_models(prompt: str) -> dict[str, Any]:
    """Run primary Gemini model, then secondary model if configured."""

    models_to_try = [MODEL_NAME]

    # Add fallback only if configured and different from primary
    if FALLBACK_MODEL and FALLBACK_MODEL != MODEL_NAME:
        models_to_try.append(FALLBACK_MODEL)

    errors: list[str] = []

    for model_index, model_name in enumerate(models_to_try):
        is_fallback = model_index > 0

        try:
            analysis = await _run_model_with_retry(
                prompt=prompt,
                model_name=model_name,
            )

            return {
                "success": True,
                "analysis": analysis,
                "model": model_name,
                "configured": True,
                "fallbackUsed": is_fallback,
                "aiStatus": (
                    "AI_FALLBACK_MODEL"
                    if is_fallback
                    else "AI_CONFIRMED"
                ),
            }

        except Exception as exc:
            formatted_error = _format_gemini_error(exc)
            errors.append(f"{model_name}: {formatted_error}")

            print(
                f"[DLQ Agent] Model {model_name} exhausted retries."
            )

    return {
        "success": False,
        "error": "All configured Gemini models failed.",
        "details": errors,
        "configured": True,
        "model": MODEL_NAME,
        "fallbackModel": FALLBACK_MODEL or None,
        "aiStatus": "AI_UNAVAILABLE",
    }


# ---------------------------------------------------------------------------
# Synchronous entrypoint
# ---------------------------------------------------------------------------


def run_agent_sync(prompt: str) -> dict[str, Any]:
    """Run Gemini synchronously with retries, fallback, and timeout."""

    _bootstrap_env()

    api_key = (
        os.environ.get("GOOGLE_API_KEY")
        or os.environ.get("GEMINI_API_KEY")
    )

    if not api_key:
        return {
            "success": False,
            "error": "Gemini API key is not configured in .env.",
            "configured": False,
            "aiStatus": "AI_UNAVAILABLE",
        }

    try:
        # Normal synchronous execution
        try:
            asyncio.get_running_loop()
            loop_is_running = True

        except RuntimeError:
            loop_is_running = False

        if loop_is_running:
            # If called from an async application, run in another thread
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(asyncio.run, _run_models(prompt))

                result = future.result(
                    timeout=(TIMEOUT_SECONDS * len(
                        [MODEL_NAME] + (
                            [FALLBACK_MODEL]
                            if FALLBACK_MODEL and FALLBACK_MODEL != MODEL_NAME
                            else []
                        )
                    ) * MAX_RETRIES) + 15
                )

        else:
            result = asyncio.run(_run_models(prompt))

        return result

    except (asyncio.TimeoutError, TimeoutError):
        return {
            "success": False,
            "error": (
                f"Gemini analysis timed out. "
                f"Configured timeout: {TIMEOUT_SECONDS} seconds per attempt."
            ),
            "configured": True,
            "model": MODEL_NAME,
            "aiStatus": "AI_UNAVAILABLE",
        }

    except Exception as exc:
        return {
            "success": False,
            "error": f"Gemini analysis failed: {_format_gemini_error(exc)}",
            "configured": True,
            "model": MODEL_NAME,
            "aiStatus": "AI_UNAVAILABLE",
        }


# ---------------------------------------------------------------------------
# Configuration status
# ---------------------------------------------------------------------------


def is_configured() -> bool:
    """Check if a Gemini API key exists."""

    _bootstrap_env()

    return bool(
        os.environ.get("GOOGLE_API_KEY")
        or os.environ.get("GEMINI_API_KEY")
    )


def get_agent_status() -> dict[str, Any]:
    """Return current AI configuration and capabilities."""

    configured = is_configured()

    return {
        "available": True,
        "configured": configured,
        "model": MODEL_NAME,
        "fallbackModel": FALLBACK_MODEL or None,
        "retryAttempts": MAX_RETRIES,
        "timeoutSeconds": TIMEOUT_SECONDS,
        "tools": [tool.__name__ for tool in TOOLS],
        "framework": "Google ADK (Agent Development Kit)",
        "platformToolsRegistered": len(shared_platform.list_tools()),
        "liveReplayEnabled": False,
    }
