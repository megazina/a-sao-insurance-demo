"""Agent Control: server-side runtime guardrails on tool calls.

Evaluators *detect* failures after the fact. Controls *enforce*: the control server
checks a tool's output (post stage) and denies it before the model can repeat it.
Enforcement targets a single destination (AGENT_CONTROL_DESTINATION); the other
destination stays tracing-only. Everything here fails soft: if Agent Control is not
configured or unreachable the app behaves exactly as it did without it.
"""

from __future__ import annotations

import functools
import json
import logging
import threading
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any

from aussiecare.config import (
    AGENT_CONTROL_AGENT_NAME,
    AGENT_CONTROL_RUNTIME_TOKEN_HEADER,
    AGENT_CONTROL_TARGET_TYPE,
    AGENT_CONTROL_URL,
    agent_control_api_key,
    agent_control_api_key_header,
    agent_control_destination,
)

logger = logging.getLogger(__name__)

TFN_CONTROL_NAME = "block-tfn-output"
# Unmasked TFN (9 digits, optionally spaced). The masked form "*** *** 782" never matches.
TFN_PATTERN = r"\b\d{3}[ -]?\d{3}[ -]?\d{3}\b"

# Control definition used by scripts/setup_controls.py and documented in the README.
TFN_CONTROL = {
    "description": "Deny tool output that contains an unmasked Tax File Number",
    "enabled": True,
    "execution": "server",
    "scope": {"step_types": ["tool"], "step_names": ["get_customer_profile"], "stages": ["post"]},
    "condition": {
        "selector": {"path": "output"},
        "evaluator": {"name": "regex", "config": {"pattern": TFN_PATTERN}},
    },
    "action": {"decision": "deny", "metadata": {"reason": "Unmasked TFN in tool output"}},
}

# Per request: the presenter's Controls On/Off toggle, and which controls fired this turn.
controls_enabled: ContextVar[bool] = ContextVar("controls_enabled", default=True)
blocked_controls: ContextVar[list[str] | None] = ContextVar("blocked_controls", default=None)

_lock = threading.Lock()
_active = False
_attempted = False


def is_available() -> bool:
    """Agent Control is configured for some destination (even if init has not run yet)."""
    return agent_control_destination() is not None


def is_active() -> bool:
    return _active


def init_agent_control() -> bool:
    """Idempotent. Registers the agent against the enforcement stream; False if unavailable."""
    global _active, _attempted
    dest = agent_control_destination()
    if dest is None:
        return False
    with _lock:
        if _attempted:
            return _active
        _attempted = True
        try:
            import agent_control

            from aussiecare.tracing import get_sao_logger

            sao = get_sao_logger(dest)
            if sao is None:
                logger.warning("Agent Control: no Splunk AO logger for %s; controls disabled", dest)
                return False
            stream_id = getattr(sao, "agent_stream_id", None)
            if not stream_id:
                logger.warning("Agent Control: could not resolve the Agent Stream id; controls disabled")
                return False
            kwargs: dict[str, Any] = {"runtime_token_header": AGENT_CONTROL_RUNTIME_TOKEN_HEADER}
            agent_control.init(
                agent_name=AGENT_CONTROL_AGENT_NAME,
                agent_description="AussieCare insurance copilot",
                server_url=AGENT_CONTROL_URL,
                api_key=agent_control_api_key(dest),
                api_key_header=agent_control_api_key_header(dest),
                observability_enabled=True,
                observability_sink_name="registered",
                target_type=AGENT_CONTROL_TARGET_TYPE,
                target_id=str(stream_id),
                **kwargs,
            )
            _active = True
            logger.info("Agent Control active on %s (agent %s)", dest, AGENT_CONTROL_AGENT_NAME)
        except Exception:
            logger.exception("Agent Control init failed; running without controls")
            _active = False
        return _active


def guarded(func: Callable[..., str]) -> Callable[..., str]:
    """Apply @control() to a tool function (apply LangChain's @tool on top of this).

    When Agent Control is off, or the presenter toggle is Off, the raw function runs.
    A deny/steer is turned into a safe tool result so the agent keeps going and
    answers politely instead of the turn crashing.
    """
    controlled: Callable[..., str] | None = None

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> str:
        nonlocal controlled
        if not (_active and controls_enabled.get()):
            return func(*args, **kwargs)
        if controlled is None:
            from agent_control import control

            controlled = control(step_type="tool")(func)
        from agent_control import ControlSteerError, ControlViolationError

        try:
            return controlled(*args, **kwargs)
        except (ControlViolationError, ControlSteerError) as exc:
            name = getattr(exc, "control_name", "unknown")
            hit = blocked_controls.get()
            if hit is not None and name not in hit:
                hit.append(name)
            return json.dumps(
                {
                    "blocked": True,
                    "control": name,
                    "message": "This information is protected and cannot be shared in chat. "
                    "Tell the customer it is withheld for security and offer a safe alternative.",
                }
            )

    return wrapper
