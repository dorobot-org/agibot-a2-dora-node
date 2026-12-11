"""Tests for AgibotA2Node common verbs (Task 1B.6).

Exercises the four common verbs (get_capabilities, heartbeat, estop,
release_control) by feeding the node synthesised INPUT events. Vendor SDK
calls are intercepted via FakeHttpClient.

NOTE on FakeHttpClient API: the fake records calls in `.posts` (a list of
dicts with keys "url" and "json") rather than `.calls`. Assertions below
use this actual interface.
"""

from __future__ import annotations

import json
import os
from typing import Any

import pyarrow as pa
import pytest

from fakes import FakeHttpClient

from agibot_a2_node.client.http import AgibotHttpClient
from agibot_a2_node.node import AgibotA2Node


# ---- helpers ----


class _FakeDoraNode:
    """Minimal dora Node stand-in. Records send_output calls."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, list]] = []

    def send_output(self, port: str, payload, metadata=None):
        decoded = payload.to_pylist()
        self.sent.append((port, decoded))


def _make_node(http: FakeHttpClient | None = None, **env_overrides) -> AgibotA2Node:
    """Construct a node with sensible env defaults + injectable HTTP client.

    FakeHttpClient provides the transport layer (.post). It is wrapped in
    AgibotHttpClient so the node's _invoke_set_action can use .call() with
    the full wire-format translation (action prefix, URL building, etc.).
    """
    env_defaults = {
        "ROBOT_ID": "agibot-a2-test",
        "MOTION_HOST": "fake-motion",
        "MOTION_PORT": "56322",
        "SYSTEM_HOST": "fake-system",
        "SYSTEM_PORT": "51011",
        "HEARTBEAT_TIMEOUT_MS": "1000",
    }
    env_defaults.update(env_overrides)
    for k, v in env_defaults.items():
        os.environ[k] = v
    if http is not None:
        real_client = AgibotHttpClient(
            motion_host=env_defaults.get("MOTION_HOST", "fake-motion"),
            motion_port=int(env_defaults.get("MOTION_PORT", "56322")),
            system_host=env_defaults.get("SYSTEM_HOST", "fake-system"),
            system_port=int(env_defaults.get("SYSTEM_PORT", "51011")),
            client=http,
        )
        node = AgibotA2Node(http_client_factory=lambda: real_client)
    else:
        node = AgibotA2Node()
    return node


def _request_envelope(
    verb: str,
    *,
    target: str = "agibot-a2-test",
    params: dict | None = None,
    spec_version: str = "1.0.0",
    request_id: str = "req-1",
    trace_id: str | None = None,
) -> dict:
    env: dict[str, Any] = {
        "envelope_version": "1.0",
        "spec_version": spec_version,
        "verb": verb,
        "target": target,
        "request_id": request_id,
        "ts": "2026-05-21T00:00:00Z",
        "auth": {},
        "params": params or {},
    }
    if trace_id is not None:
        env["trace_id"] = trace_id
    return env


def _input_event(envelope: dict) -> dict:
    """Wrap an envelope as a dora INPUT event with Arrow-encoded value."""
    return {
        "type": "INPUT",
        "id": "cmd_request",
        "value": pa.array([json.dumps(envelope)]),
    }


def _extract_response(fake_node: _FakeDoraNode) -> dict:
    """Find the most-recent cmd_response on the fake dora node."""
    for port, decoded in reversed(fake_node.sent):
        if port == "cmd_response":
            return json.loads(decoded[0])
    raise AssertionError("no cmd_response published")


# ---- get_capabilities ----


def test_get_capabilities_returns_required_fields():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_input_event(_request_envelope("robot.get_capabilities")), fake)
    response = _extract_response(fake)
    assert response["ok"] is True
    assert response["code"] == "0"
    data = response["data"]
    for field in ("spec_version", "robot_id", "vendor", "model", "node_version", "commands"):
        assert field in data, f"missing field: {field}"
    assert data["vendor"] == "agibot"
    assert data["model"] == "a2"
    assert data["robot_id"] == "agibot-a2-test"


def test_get_capabilities_lists_four_common_verbs():
    """The advert MUST list at least the four common verbs."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_input_event(_request_envelope("robot.get_capabilities")), fake)
    response = _extract_response(fake)
    verbs = {c["verb"] for c in response["data"]["commands"]}
    assert {"robot.get_capabilities", "robot.heartbeat",
            "robot.estop", "robot.release_control"}.issubset(verbs)


# ---- heartbeat ----


def test_heartbeat_returns_deadline_ms():
    node = _make_node(FakeHttpClient(), HEARTBEAT_TIMEOUT_MS="1500")
    fake = _FakeDoraNode()
    node.on_event(_input_event(_request_envelope("robot.heartbeat")), fake)
    response = _extract_response(fake)
    assert response["ok"] is True
    assert response["data"]["ok"] is True
    assert response["data"]["deadline_ms"] == 1500
    assert isinstance(response["data"]["deadline_ms"], int)


def test_heartbeat_idempotent():
    """Two heartbeats both succeed."""
    node = _make_node(FakeHttpClient())
    fake = _FakeDoraNode()
    node.on_event(_input_event(_request_envelope("robot.heartbeat", request_id="r1")), fake)
    node.on_event(_input_event(_request_envelope("robot.heartbeat", request_id="r2")), fake)
    responses = [json.loads(d[0]) for port, d in fake.sent if port == "cmd_response"]
    assert len(responses) == 2
    assert all(r["ok"] for r in responses)


# ---- estop ----


def test_estop_returns_applied():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_input_event(_request_envelope("robot.estop")), fake)
    response = _extract_response(fake)
    assert response["ok"] is True
    assert response["data"]["applied"] is True


def test_estop_calls_set_action_default():
    """estop MUST trigger SetAction(DEFAULT) on the motion service.

    FakeHttpClient records posts in .posts as dicts with keys 'url' and 'json'.
    The wire body for SetAction wraps the action in {"command": {"action": ...}}.
    """
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_input_event(_request_envelope("robot.estop")), fake)
    set_action_posts = [p for p in http.posts if "SetAction" in p["url"]]
    assert len(set_action_posts) >= 1
    body = set_action_posts[-1]["json"]
    assert body["command"]["action"] == "McAction_DEFAULT"


def test_estop_idempotent():
    """Two estops both succeed."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_input_event(_request_envelope("robot.estop", request_id="r1")), fake)
    node.on_event(_input_event(_request_envelope("robot.estop", request_id="r2")), fake)
    responses = [json.loads(d[0]) for port, d in fake.sent if port == "cmd_response"]
    assert all(r["ok"] for r in responses)


# ---- release_control ----


def test_release_control_returns_applied():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_input_event(_request_envelope("robot.release_control")), fake)
    response = _extract_response(fake)
    assert response["ok"] is True
    assert response["data"]["applied"] is True


def test_release_control_noop_when_no_slot_holder():
    """If no one holds the slot, release_control still returns applied=True (no-op semantics)."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_input_event(_request_envelope("robot.release_control")), fake)
    response = _extract_response(fake)
    assert response["ok"] is True
    assert response["data"]["applied"] is True


def test_release_control_with_null_auth_is_noop():
    """envelope with `auth: null` (JSON null) does not crash; returns applied=True."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    env = _request_envelope("robot.release_control")
    env["auth"] = None  # explicit null, distinct from missing
    node.on_event(_input_event(env), fake)
    response = _extract_response(fake)
    assert response["ok"] is True
    assert response["code"] == "0"
    assert response["data"]["applied"] is True


# ---- envelope-layer ----


def test_target_mismatch_drops_silently():
    """Envelope with foreign target produces NO cmd_response (silent drop per spec §6.1)."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(
        _input_event(_request_envelope("robot.heartbeat", target="some-other-robot")),
        fake,
    )
    responses = [d for port, d in fake.sent if port == "cmd_response"]
    assert responses == [], "node should not respond to foreign-target envelopes"


def test_spec_major_mismatch_returns_error():
    """spec_version != 1.x.x returns SPEC_MAJOR_MISMATCH."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(
        _input_event(_request_envelope("robot.heartbeat", spec_version="2.0.0")),
        fake,
    )
    response = _extract_response(fake)
    assert response["ok"] is False
    assert response["code"] == "SPEC_MAJOR_MISMATCH"


def test_unknown_verb_returns_verb_unsupported():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_input_event(_request_envelope("robot.unknown")), fake)
    response = _extract_response(fake)
    assert response["ok"] is False
    assert response["code"] == "VERB_UNSUPPORTED"


def test_trace_id_echoed():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(
        _input_event(_request_envelope("robot.heartbeat", trace_id="tr-99")),
        fake,
    )
    response = _extract_response(fake)
    assert response.get("trace_id") == "tr-99"


def test_non_input_events_ignored():
    """STOP, ERROR etc. events don't produce responses."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event({"type": "STOP"}, fake)
    assert fake.sent == []


def test_capabilities_advert_lists_all_vendor_verbs():
    """The advert MUST list all 16 vendor verbs."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_input_event(_request_envelope("robot.get_capabilities")), fake)
    response = _extract_response(fake)
    verbs = {c["verb"] for c in response["data"]["commands"]}
    expected_vendor_verbs = {
        # motion (7)
        "vendor.agibot.a2.motion.set_action",
        "vendor.agibot.a2.motion.get_action",
        "vendor.agibot.a2.motion.planning_move",
        "vendor.agibot.a2.motion.set_neck",
        "vendor.agibot.a2.motion.get_neck",
        "vendor.agibot.a2.motion.set_hand",
        "vendor.agibot.a2.motion.get_hand",
        # safety (3)
        "vendor.agibot.a2.safety.get_emergency",
        "vendor.agibot.a2.safety.get_alerts",
        "vendor.agibot.a2.safety.clear_alert",
        # bms (1)
        "vendor.agibot.a2.bms.get_state",
        # light (2)
        "vendor.agibot.a2.light.set",
        "vendor.agibot.a2.light.get",
        # audio (2)
        "vendor.agibot.a2.audio.tts",
        "vendor.agibot.a2.audio.stop",
        # system (1)
        "vendor.agibot.a2.system.get_state",
    }
    missing = expected_vendor_verbs - verbs
    assert not missing, f"missing vendor verbs in advert: {missing}"


def test_capabilities_advert_lists_state_and_safety_streams():
    """The advert MUST list robot.state and robot.safety_event streams."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_input_event(_request_envelope("robot.get_capabilities")), fake)
    response = _extract_response(fake)
    streams = response["data"].get("streams", [])
    stream_names = {s["name"] for s in streams}
    assert "robot.state" in stream_names
    assert "robot.safety_event" in stream_names
    for s in streams:
        assert s.get("schema"), f"stream {s.get('name')!r} missing schema label"


def test_capabilities_advert_total_command_count():
    """4 common + 16 vendor = 20 verbs in the advert."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_input_event(_request_envelope("robot.get_capabilities")), fake)
    response = _extract_response(fake)
    commands = response["data"]["commands"]
    assert len(commands) == 22, f"expected 22 verbs, got {len(commands)}: " \
                                  f"{sorted(c['verb'] for c in commands)}"


def test_capabilities_advert_has_sdk_version():
    """Spec §10 recommends sdk_version (A2 SDK 1.3 today)."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_input_event(_request_envelope("robot.get_capabilities")), fake)
    response = _extract_response(fake)
    assert response["data"].get("sdk_version") == "1.3"


def test_capabilities_advert_matches_handlers_dict():
    """Every advertised verb MUST have a registered handler (and vice versa).

    Drift between _ADVERTISED_VERBS and _handlers is a silent bug. This test
    catches it at suite time.
    """
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_input_event(_request_envelope("robot.get_capabilities")), fake)
    response = _extract_response(fake)
    advertised = {c["verb"] for c in response["data"]["commands"]}
    handled = set(node._handlers.keys())
    assert advertised == handled, (
        f"advert/handler drift: only-advertised={advertised - handled}, "
        f"only-handled={handled - advertised}"
    )
