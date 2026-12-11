#!/usr/bin/env python3
"""Mode B driver — emits one robot.heartbeat envelope per 2 s tick.

Used by examples/dataflow-standalone.yml. Sends the §7.1 envelope shape
defined in SPEC-VENDOR-NODE-V1 to exercise the vendor node end-to-end
in standalone Dora mode without ARP SDK in the loop.
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone

import pyarrow as pa
from dora import Node


ROBOT_ID = os.environ.get("ROBOT_ID", "agibot-a2-001")


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _heartbeat_envelope() -> dict:
    return {
        "envelope_version": "1.0",
        "spec_version": "1.0.0",
        "verb": "robot.heartbeat",
        "target": ROBOT_ID,
        "request_id": str(uuid.uuid4()),
        "ts": _now_iso(),
        "auth": {},
        "params": {},
    }


def main() -> None:
    node = Node()
    for event in node:
        if event["type"] != "INPUT" or event["id"] != "tick":
            continue
        envelope = _heartbeat_envelope()
        node.send_output("cmd_request", pa.array([json.dumps(envelope)]))
        print(f"DRIVER -> cmd_request verb=robot.heartbeat request_id={envelope['request_id']}",
              flush=True)


if __name__ == "__main__":
    main()
