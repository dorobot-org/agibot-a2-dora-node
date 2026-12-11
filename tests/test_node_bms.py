"""Tests for AgibotA2Node BMS verbs (Task 1B.7 — bms family).

vendor.agibot.a2.bms.get_state  →  HalBmsService/GetBmsState {}
"""

from __future__ import annotations

import json
import os

import pyarrow as pa
import pytest

from fakes import FakeHttpClient, FakeResponse

from agibot_a2_node.client.http import AgibotHttpClient
from agibot_a2_node.node import AgibotA2Node


# ---- test helpers (local copies of pattern from test_node_common_verbs) ----


class _FakeDoraNode:
    def __init__(self) -> None:
        self.sent: list[tuple[str, list]] = []

    def send_output(self, port: str, payload, metadata=None):
        self.sent.append((port, payload.to_pylist()))


def _make_node(http: FakeHttpClient | None = None, **env_overrides) -> AgibotA2Node:
    env = {
        "ROBOT_ID": "agibot-a2-test",
        "MOTION_HOST": "fake-motion",
        "MOTION_PORT": "56322",
        "SYSTEM_HOST": "fake-system",
        "SYSTEM_PORT": "51011",
        "HEARTBEAT_TIMEOUT_MS": "1000",
    }
    env.update(env_overrides)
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


# ---- bms.get_state ----


def test_bms_get_state_ok():
    http = FakeHttpClient(replies={
        ("HalBmsService", "GetBmsState"): {
            "header": {"code": 0, "msg": ""},
            "soc": 85,
            "voltage": 48.2,
        }
    })
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.bms.get_state")), fake)
    r = _resp(fake)
    assert r["ok"] is True
    assert r["code"] == "0"
    data = r["data"]
    assert data["soc"] == 85
    assert data["voltage"] == 48.2


def test_bms_get_state_hits_correct_url():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.bms.get_state")), fake)
    assert any("HalBmsService" in p["url"] and "GetBmsState" in p["url"]
               for p in http.posts)


def test_bms_get_state_vendor_error_returned():
    from agibot_a2_node.client.http import AgibotActionError

    http = FakeHttpClient(replies={
        ("HalBmsService", "GetBmsState"): {
            "header": {"code": 42, "msg": "bms not ready"},
        }
    })
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.bms.get_state")), fake)
    r = _resp(fake)
    assert r["ok"] is False
    assert r["code"] == "VENDOR_ERROR"
    assert r["data"]["vendor_code"] == 42
