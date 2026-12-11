"""Tests for AgibotA2Node Light verbs (Task 1B.7 — light family).

vendor.agibot.a2.light.set  →  HalRgbLightService/SetRgbLightCommand {r,g,b,brightness,effect}
vendor.agibot.a2.light.get  →  HalRgbLightService/GetRgbLightState {}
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


# ---- light.set ----


def test_light_set_ok():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.light.set",
                               params={"r": 255, "g": 0, "b": 0, "brightness": 100, "effect": "solid"})), fake)
    r = _resp(fake)
    assert r["ok"] is True
    assert r["data"]["applied"] is True


def test_light_set_hits_correct_url_and_body():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.light.set",
                               params={"r": 128, "g": 64, "b": 32, "brightness": 50})), fake)
    posts = [p for p in http.posts if "HalRgbLightService" in p["url"] and "SetRgbLightCommand" in p["url"]]
    assert len(posts) == 1
    body = posts[0]["json"]
    assert body["r"] == 128
    assert body["g"] == 64
    assert body["b"] == 32
    assert body["brightness"] == 50


def test_light_set_partial_params():
    """Only provided fields are forwarded (effect omitted → not in body)."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.light.set",
                               params={"r": 0, "g": 255, "b": 0})), fake)
    r = _resp(fake)
    assert r["ok"] is True
    posts = [p for p in http.posts if "SetRgbLightCommand" in p["url"]]
    body = posts[0]["json"]
    assert "effect" not in body


# ---- light.get ----


def test_light_get_ok():
    http = FakeHttpClient(replies={
        ("HalRgbLightService", "GetRgbLightState"): {
            "header": {"code": 0, "msg": ""},
            "r": 100, "g": 50, "b": 200,
        }
    })
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.light.get")), fake)
    r = _resp(fake)
    assert r["ok"] is True
    assert r["data"]["r"] == 100
    assert r["data"]["b"] == 200


def test_light_get_hits_correct_url():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.light.get")), fake)
    assert any("HalRgbLightService" in p["url"] and "GetRgbLightState" in p["url"]
               for p in http.posts)
