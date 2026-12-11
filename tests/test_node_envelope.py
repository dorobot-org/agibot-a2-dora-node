"""Tests for AgibotA2Node envelope-layer behavior (Task 1B.13).

Focused on spec §7.1 request_id dedup: two cmd_request envelopes with
identical request_ids inside the 5-minute window MUST yield byte-for-byte
identical responses (including the original `ts`), without re-invoking the
verb handler.
"""

from __future__ import annotations

import json
import os
from typing import Any

import pyarrow as pa

from fakes import FakeHttpClient

from agibot_a2_node.client.http import AgibotHttpClient
from agibot_a2_node.node import AgibotA2Node


# ---- helpers (mirrored from test_node_common_verbs.py to keep this file standalone) ----


class _FakeDoraNode:
    def __init__(self) -> None:
        self.sent: list[tuple[str, list]] = []

    def send_output(self, port: str, payload, metadata=None):
        decoded = payload.to_pylist()
        self.sent.append((port, decoded))


def _make_node(http: FakeHttpClient) -> AgibotA2Node:
    env_defaults = {
        "ROBOT_ID": "agibot-a2-test",
        "MOTION_HOST": "fake-motion",
        "MOTION_PORT": "56322",
        "SYSTEM_HOST": "fake-system",
        "SYSTEM_PORT": "51011",
        "HEARTBEAT_TIMEOUT_MS": "1000",
    }
    for k, v in env_defaults.items():
        os.environ[k] = v
    real_client = AgibotHttpClient(
        motion_host="fake-motion",
        motion_port=56322,
        system_host="fake-system",
        system_port=51011,
        client=http,
    )
    return AgibotA2Node(http_client_factory=lambda: real_client)


def _envelope(verb: str, *, request_id: str, target: str = "agibot-a2-test") -> dict:
    return {
        "envelope_version": "1.0",
        "spec_version": "1.0.0",
        "verb": verb,
        "target": target,
        "request_id": request_id,
        "ts": "2026-05-21T00:00:00Z",
        "auth": {},
        "params": {},
    }


def _input_event(envelope: dict) -> dict:
    return {
        "type": "INPUT",
        "id": "cmd_request",
        "value": pa.array([json.dumps(envelope)]),
    }


def _responses(fake: _FakeDoraNode) -> list[dict]:
    return [json.loads(d[0]) for port, d in fake.sent if port == "cmd_response"]


# ---- spec §7.1 dedup ----


def test_request_id_dedup_returns_cached_response():
    """Spec §7.1: second send with same request_id MUST return identical response."""
    node = _make_node(FakeHttpClient())
    fake = _FakeDoraNode()
    env = _envelope("robot.heartbeat", request_id="dup-001")

    node.on_event(_input_event(env), fake)
    node.on_event(_input_event(env), fake)

    responses = _responses(fake)
    assert len(responses) == 2, "expected one response per call"
    # Byte-for-byte equal (including `ts`) — the second call MUST return the
    # cached response from the first, not re-execute the handler.
    assert responses[0] == responses[1], (
        f"dedup violated: first={responses[0]!r}, second={responses[1]!r}"
    )


def test_request_id_dedup_does_not_reinvoke_handler():
    """Duplicate request_id MUST NOT trigger another vendor HTTP call."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    env = _envelope("robot.estop", request_id="dup-002")

    node.on_event(_input_event(env), fake)
    posts_after_first = len(http.posts)
    node.on_event(_input_event(env), fake)
    posts_after_second = len(http.posts)

    assert posts_after_second == posts_after_first, (
        "second on_event for duplicate request_id triggered another HTTP call; "
        "handler MUST NOT be re-invoked"
    )


def test_distinct_request_ids_get_distinct_responses():
    """Two heartbeats with distinct request_ids both reach the handler."""
    node = _make_node(FakeHttpClient())
    fake = _FakeDoraNode()

    node.on_event(_input_event(_envelope("robot.heartbeat", request_id="r-a")), fake)
    node.on_event(_input_event(_envelope("robot.heartbeat", request_id="r-b")), fake)

    responses = _responses(fake)
    assert len(responses) == 2
    assert responses[0]["request_id"] == "r-a"
    assert responses[1]["request_id"] == "r-b"


def test_empty_request_id_skips_dedup():
    """Missing/empty request_id MUST NOT collapse into a single cached response."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()

    node.on_event(_input_event(_envelope("robot.estop", request_id="")), fake)
    posts_after_first = len(http.posts)
    node.on_event(_input_event(_envelope("robot.estop", request_id="")), fake)
    posts_after_second = len(http.posts)

    # Without dedup the second estop MUST still call the vendor SDK.
    assert posts_after_second > posts_after_first, (
        "empty request_id was treated as duplicate; spec §7.1 requires a "
        "caller-generated UUID v4 — empty IDs are caller bugs, not dedup keys"
    )
