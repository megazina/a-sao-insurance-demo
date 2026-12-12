#!/usr/bin/env python3
"""Create the AussieCare control and attach it to the Agent Stream (idempotent).

Usage:
  python scripts/setup_controls.py [--dry-run]

Targets AGENT_CONTROL_DESTINATION (saas by default), using AGENT_CONTROL_URL and the
destination's existing Splunk credentials from .env. The same thing can be done in the
UI: Controls > Create new control, then Agent Stream > Controls > Add control.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx

from aussiecare.config import (
    AGENT_CONTROL_TARGET_TYPE,
    AGENT_CONTROL_URL,
    agent_control_api_key,
    agent_control_api_key_header,
    agent_control_destination,
    format_destinations,
)
from aussiecare.controls import TFN_CONTROL, TFN_CONTROL_NAME
from aussiecare.tracing import get_sao_logger

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("setup_controls")


async def run(dest: str, stream_id: str) -> None:
    from agent_control import AgentControlClient, controls

    async with AgentControlClient(
        base_url=AGENT_CONTROL_URL,
        api_key=agent_control_api_key(dest),
        api_key_header=agent_control_api_key_header(dest),
    ) as client:
        try:
            created = await controls.create_control(client, name=TFN_CONTROL_NAME, data=TFN_CONTROL)
            control_id = created["control_id"]
            log.info("Created control %s (id %s)", TFN_CONTROL_NAME, control_id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 409:
                raise
            found = await controls.list_controls(client, name=TFN_CONTROL_NAME, cloned=False)
            match = next((c for c in found.get("controls", []) if c.get("name") == TFN_CONTROL_NAME), None)
            if match is None:
                raise SystemExit(f"Control {TFN_CONTROL_NAME} exists but could not be found; attach it in the UI.")
            control_id = match["id"]
            log.info("Control %s already exists (id %s)", TFN_CONTROL_NAME, control_id)
        try:
            bound = await controls.clone_and_bind_control(
                client, control_id, target_type=AGENT_CONTROL_TARGET_TYPE, target_id=stream_id
            )
            log.info("Attached to Agent Stream %s: %s", stream_id, json.dumps(bound)[:200])
        except httpx.HTTPStatusError as exc:
            log.warning(
                "Could not attach (%s). If it is already attached this is fine; otherwise attach it in "
                "the Agent Stream's Controls tab.",
                exc.response.status_code,
            )


def main() -> None:
    dry = "--dry-run" in sys.argv[1:]
    dest = agent_control_destination()
    if dest is None:
        raise SystemExit("Agent Control is not configured. Set AGENT_CONTROL_URL (and creds) in .env.")
    print(f"Destination: {format_destinations([dest])}\nServer: {AGENT_CONTROL_URL}")
    print(f"Control: {TFN_CONTROL_NAME}\n{json.dumps(TFN_CONTROL, indent=2)}")
    if dry:
        return
    sao = get_sao_logger(dest)
    stream_id = getattr(sao, "agent_stream_id", None) if sao else None
    if not stream_id:
        raise SystemExit("Could not resolve the Agent Stream id; check project and stream in .env.")
    asyncio.run(run(dest, str(stream_id)))


if __name__ == "__main__":
    main()
