"""Tests for the two new vendor verbs:

  - vendor.agibot.a2.state.get_snapshot   (RPC view of the streamed state)
  - vendor.agibot.a2.diagnostics.ping     (uptime + version, no external hops)
"""

from __future__ import annotations

import json
import os

import pyarrow as pa

from fakes import FakeHttpClient

from agibot_a2_node.client.http import AgibotHttpClient
from agibot_a2_node.node import AgibotA2Node


class _FakeDoraNode:
    def __init__(self) -> None:
        self.sent: list[tuple[str, list]] = []

    def send_output(self, port, payload, metadata=None):
        self.sent.append((port, payload.to_pylist()))


def _make_node(http: FakeHttpClient) -> AgibotA2Node:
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
    real_client = AgibotHttpClient(
        motion_host=env["MOTION_HOST"],
        motion_port=int(env["MOTION_PORT"]),
        system_host=env["SYSTEM_HOST"],
        system_port=int(env["SYSTEM_PORT"]),
        client=http,
    )
    return AgibotA2Node(http_client_factory=lambda: real_client)


def _req(verb: str, *, params: dict | None = None) -> dict:
    return {
        "envelope_version": "1.0",
        "spec_version": "1.0.0",
        "verb": verb,
        "target": "agibot-a2-test",
        "request_id": "req-1",
        "ts": "2026-05-23T00:00:00Z",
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


# ---- state.get_snapshot ----


def test_state_get_snapshot_returns_wire_format():
    """The snapshot returns wire-normalized enum strings (NOT vendor McAction_*)."""
    http = FakeHttpClient(replies={
        ("McActionService", "GetAction"): {
            "header": {"code": 0, "msg": "", "trace_id": "trace-123"},
            "action": "DEFAULT",
        },
        ("McBaseService", "GetState"): {
            "header": {"code": 0, "msg": ""},
            "state": "Ready",
            "status": "IN_READY",
        },
    })
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.state.get_snapshot")), fake)
    r = _resp(fake)

    assert r["ok"] is True
    assert r["code"] == "0"
    assert r["data"] == {
        "a2_action": "DEFAULT",
        "a2_system_state": "Ready",
        "a2_status": "IN_READY",
        "a2_trace_id": "trace-123",
    }


def test_state_get_snapshot_polls_both_services():
    """One snapshot call must invoke both GetAction and GetState."""
    http = FakeHttpClient(replies={
        ("McActionService", "GetAction"): {"header": {"code": 0}, "action": "DEFAULT"},
        ("McBaseService", "GetState"): {"header": {"code": 0}, "state": "Ready",
                                         "status": "IN_READY"},
    })
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.state.get_snapshot")), fake)

    urls = [p["url"] for p in http.posts]
    assert any("McActionService" in u and "GetAction" in u for u in urls)
    assert any("McBaseService" in u and "GetState" in u for u in urls)


def test_state_get_snapshot_vendor_unreachable_returns_error():
    """If both poll calls fail, snapshot surfaces a VENDOR_ERROR (not ok)."""
    from agibot_a2_node.client.http import AgibotHttpError
    http = FakeHttpClient(
        raises=AgibotHttpError("simulated network failure", "fake-motion", 56322),
    )
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.state.get_snapshot")), fake)
    r = _resp(fake)
    assert r["ok"] is False


# ---- diagnostics.ping ----


def test_diagnostics_ping_returns_identity_and_uptime():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.diagnostics.ping")), fake)
    r = _resp(fake)

    assert r["ok"] is True
    assert r["code"] == "0"
    d = r["data"]
    assert d["ok"] is True
    assert d["vendor"] == "agibot"
    assert d["model"] == "a2"
    assert d["sdk_version"] == "1.3"
    assert d["node_version"] == "0.1.0"
    assert isinstance(d["uptime_s"], (int, float)) and d["uptime_s"] >= 0
    assert isinstance(d["server_ts_ms"], int)


def test_diagnostics_ping_echoes_caller_token():
    """If caller passes `echo`, server returns it verbatim — handy for latency probes."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(
        _event(_req("vendor.agibot.a2.diagnostics.ping", params={"echo": "phone-abc-123"})),
        fake,
    )
    r = _resp(fake)
    assert r["data"]["echo"] == "phone-abc-123"


def test_diagnostics_ping_makes_no_external_vendor_calls():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.diagnostics.ping")), fake)
    # Ping shouldn't touch the vendor HTTP API at all
    assert http.posts == []


# ---- capabilities advert includes the new verbs ----


def test_capabilities_advert_includes_state_and_diagnostics_verbs():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("robot.get_capabilities")), fake)
    r = _resp(fake)
    verbs = {c["verb"] for c in r["data"]["commands"]}
    assert "vendor.agibot.a2.state.get_snapshot" in verbs
    assert "vendor.agibot.a2.diagnostics.ping" in verbs
