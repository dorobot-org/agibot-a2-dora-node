"""Tests for AgibotA2Node System verbs (Task 1B.7 — system family).

vendor.agibot.a2.system.get_state  →  McBaseService/GetState {}
(NOT SystemService/GetSystemState — that endpoint does not exist on A2 hardware)
"""

from __future__ import annotations

import json
import os

import pyarrow as pa

from fakes import FakeHttpClient

from agibot_a2_node.client.http import AgibotHttpClient
from agibot_a2_node.node import AgibotA2Node


# ---- test helpers ----


class _FakeDoraNode:
    def __init__(self) -> None:
        self.sent: list[tuple[str, list]] = []

    def send_output(self, port: str, payload, metadata=None):
        self.sent.append((port, payload.to_pylist()))


def _make_node(http: FakeHttpClient | None = None) -> AgibotA2Node:
    env = {
        "ROBOT_ID": "agibot-a2-test",
        "MOTION_HOST": "fake-motion",
        "MOTION_PORT": "56322",
        "SYSTEM_HOST": "fake-system",
        "SYSTEM_PORT": "51011",
        "HEARTBEAT_TIMEOUT_MS": "1000",
    }
    for k, v in env.items():
        os.environ[k] = v
    if http is not None:
        real_client = AgibotHttpClient(
            motion_host=env["MOTION_HOST"],
            motion_port=int(env["MOTION_PORT"]),
            system_host=env["SYSTEM_HOST"],
            system_port=int(env["SYSTEM_PORT"]),
            client=http,
        )
        return AgibotA2Node(http_client_factory=lambda: real_client)
    return AgibotA2Node()


def _req(verb: str, *, params: dict | None = None, request_id: str = "req-1") -> dict:
    return {
        "envelope_version": "1.0",
        "spec_version": "1.0.0",
        "verb": verb,
        "target": "agibot-a2-test",
        "request_id": request_id,
        "ts": "2026-05-21T00:00:00Z",
        "auth": {},
        "params": params or {},
    }


def _event(envelope: dict) -> dict:
    return {"type": "INPUT", "id": "cmd_request",
            "value": pa.array([json.dumps(envelope)])}


def _resp(fake: _FakeDoraNode) -> dict:
    for port, decoded in reversed(fake.sent):
        if port == "cmd_response":
            return json.loads(decoded[0])
    raise AssertionError("no cmd_response published")


# ---- system.get_state ----


def test_system_get_state_ok():
    http = FakeHttpClient(replies={
        ("McBaseService", "GetState"): {
            "header": {"code": 0, "msg": ""},
            "state": "Ready",
            "status": "IN_READY",
        }
    })
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.system.get_state")), fake)
    r = _resp(fake)
    assert r["ok"] is True
    assert r["code"] == "0"
    assert r["data"]["state"] == "Ready"
    assert r["data"]["status"] == "IN_READY"


def test_system_get_state_hits_mcbase_not_system_service():
    """Must call McBaseService/GetState directly, NOT SystemService/GetSystemState."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.system.get_state")), fake)
    assert any("McBaseService" in p["url"] and "GetState" in p["url"]
               for p in http.posts), "Expected McBaseService/GetState call"
    assert not any("SystemService" in p["url"] for p in http.posts), \
        "SystemService/GetSystemState must NOT be called (does not exist on A2)"


def test_system_get_state_vendor_error():
    http = FakeHttpClient(replies={
        ("McBaseService", "GetState"): {
            "header": {"code": 7, "msg": "not ready"},
        }
    })
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.system.get_state")), fake)
    r = _resp(fake)
    assert r["ok"] is False
    assert r["code"] == "VENDOR_ERROR"
    assert r["data"]["vendor_code"] == 7
