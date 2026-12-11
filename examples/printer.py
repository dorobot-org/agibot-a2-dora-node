#!/usr/bin/env python3
"""Mode B sink — prints every event the vendor node publishes.

Subscribes to cmd_response / capabilities / state / safety_event from the
agibot_a2 node and writes one tagged line per message. Used by
examples/dataflow-standalone.yml.
"""
from __future__ import annotations

from dora import Node


TAGS = {
    "cmd_response": "RESPONSE",
    "capabilities": "CAPABILITIES",
    "state": "STATE",
    "safety_event": "SAFETY",
}


def main() -> None:
    node = Node()
    for event in node:
        if event["type"] != "INPUT":
            continue
        port = event["id"]
        tag = TAGS.get(port, port.upper())
        try:
            value = event["value"][0].as_py()
        except Exception as exc:  # noqa: BLE001
            print(f"{tag} <decode error: {exc}>", flush=True)
            continue
        print(f"{tag} {value}", flush=True)


if __name__ == "__main__":
    main()
