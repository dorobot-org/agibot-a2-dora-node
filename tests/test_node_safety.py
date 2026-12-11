"""Tests for AgibotA2Node Safety verbs (Task 1B.7 — safety family).

vendor.agibot.a2.safety.get_emergency  →  HalEmergencyService/GetEmergencyState {}
vendor.agibot.a2.safety.get_alerts     →  HDSService/GetAlertList {}
vendor.agibot.a2.safety.clear_alert    →  HDSService/ClearAlert {alert_id}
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


# ---- safety.get_emergency ----


def test_safety_get_emergency_ok():
    http = FakeHttpClient(replies={
        ("HalEmergencyService", "GetEmergencyState"): {
            "header": {"code": 0, "msg": ""},
            "emergency": False,
            "state": "normal",
        }
    })
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.safety.get_emergency")), fake)
    r = _resp(fake)
    assert r["ok"] is True
    assert r["data"]["emergency"] is False


def test_safety_get_emergency_hits_correct_url():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.safety.get_emergency")), fake)
    assert any("HalEmergencyService" in p["url"] and "GetEmergencyState" in p["url"]
               for p in http.posts)


# ---- safety.get_alerts ----


def test_safety_get_alerts_ok():
    http = FakeHttpClient(replies={
        ("HDSService", "GetAlertList"): {
            "header": {"code": 0, "msg": ""},
            "alerts": [{"id": 1, "level": "warn", "msg": "battery low"}],
        }
    })
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.safety.get_alerts")), fake)
    r = _resp(fake)
    assert r["ok"] is True
    assert len(r["data"]["alerts"]) == 1
    assert r["data"]["alerts"][0]["id"] == 1


def test_safety_get_alerts_hits_correct_url():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.safety.get_alerts")), fake)
    assert any("HDSService" in p["url"] and "GetAlertList" in p["url"]
               for p in http.posts)


# ---- safety.clear_alert ----


def test_safety_clear_alert_ok():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.safety.clear_alert",
                               params={"alert_id": 42})), fake)
    r = _resp(fake)
    assert r["ok"] is True
    assert r["data"]["applied"] is True


def test_safety_clear_alert_sends_correct_body():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.safety.clear_alert",
                               params={"alert_id": 99})), fake)
    posts = [p for p in http.posts if "HDSService" in p["url"] and "ClearAlert" in p["url"]]
    assert len(posts) == 1
    assert posts[0]["json"]["alert_id"] == 99


def test_safety_clear_alert_missing_id_returns_invalid_params():
    """alert_id is required; missing → INVALID_PARAMS (spec §9)."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.safety.clear_alert", params={})), fake)
    r = _resp(fake)
    assert r["ok"] is False
    assert r["code"] == "INVALID_PARAMS"
