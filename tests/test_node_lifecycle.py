"""Tests for AgibotA2Node lifecycle: start (advert publish), state poller, watchdog tick.

Task 1B.9 — verifies start(), publish_state_once(), tick_watchdog_once().

FakeHttpClient API (from tests/fakes.py):
  - replies: Dict[tuple[str, str], dict]  — keyed by (service, method)
  - raises: Optional[BaseException]        — raised on any .post() call
  - posts: List[dict]                      — record of all .post() calls

AgibotStatePoller calls two endpoints per poll:
  ("McActionService", "GetAction") and ("McBaseService", "GetState").

Action values on the wire carry the "McAction_" prefix, which
AgibotHttpClient._parse_payload() strips before returning to callers.
"""

from __future__ import annotations

import json
import os
import time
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

    def send_output(self, port: str, payload: Any, metadata: Any = None) -> None:
        decoded = payload.to_pylist() if hasattr(payload, "to_pylist") else list(payload)
        self.sent.append((port, decoded))


def _make_node(
    http: FakeHttpClient | None = None, **env_overrides: str
) -> AgibotA2Node:
    """Construct AgibotA2Node with test env + injectable FakeHttpClient."""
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
    if http is None:
        http = FakeHttpClient()
    real_http = AgibotHttpClient(
        motion_host=env_defaults["MOTION_HOST"],
        motion_port=int(env_defaults["MOTION_PORT"]),
        system_host=env_defaults["SYSTEM_HOST"],
        system_port=int(env_defaults["SYSTEM_PORT"]),
        client=http,
    )
    return AgibotA2Node(http_client_factory=lambda: real_http)


def _extract_streams(fake_node: _FakeDoraNode, port: str) -> list[dict]:
    """Return all decoded JSON envelopes published on `port`."""
    results = []
    for p, decoded in fake_node.sent:
        if p == port:
            results.append(json.loads(decoded[0]))
    return results


# ---- Happy-path reply fixtures ----

_GOOD_GET_ACTION = {
    "header": {"code": 0, "msg": "", "trace_id": "tr-1"},
    "action": "McAction_DEFAULT",
}
_GOOD_GET_STATE = {
    "header": {"code": 0, "msg": "", "trace_id": "tr-1"},
    "state": "Ready",
    "status": "IN_READY",
}


# ---- start() — capabilities advert ----


def test_start_publishes_capabilities_advert_once():
    node = _make_node()
    fake = _FakeDoraNode()
    node.start(fake)
    node.stop()
    caps = _extract_streams(fake, "capabilities")
    assert len(caps) == 1
    advert = caps[0]
    assert advert["robot_id"] == "agibot-a2-test"
    assert advert["vendor"] == "agibot"
    assert advert["model"] == "a2"
    assert len(advert["commands"]) == 22


def test_start_is_idempotent():
    """Calling start twice still publishes the advert exactly once."""
    node = _make_node()
    fake = _FakeDoraNode()
    node.start(fake)
    node.start(fake)  # second call: no-op
    node.stop()
    caps = _extract_streams(fake, "capabilities")
    assert len(caps) == 1


def test_start_advert_has_expected_streams():
    """Advert streams list matches the two declared streams."""
    node = _make_node()
    fake = _FakeDoraNode()
    node.start(fake)
    node.stop()
    advert = _extract_streams(fake, "capabilities")[0]
    stream_names = [s["name"] for s in advert["streams"]]
    assert "robot.state" in stream_names
    assert "robot.safety_event" in stream_names


# ---- publish_state_once ----


def test_publish_state_once_publishes_state_envelope():
    """A successful poll produces a §7.3 stream envelope on 'state'."""
    http = FakeHttpClient(replies={
        ("McActionService", "GetAction"): _GOOD_GET_ACTION,
        ("McBaseService", "GetState"): _GOOD_GET_STATE,
    })
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.publish_state_once(fake)
    states = _extract_streams(fake, "state")
    assert len(states) == 1
    env = states[0]
    # §7.3 envelope fields
    assert env["envelope_version"] == "1.0"
    assert env["spec_version"] == "1.0.0"
    assert env["stream"] == "robot.state"
    assert env["schema"] == "vendor.agibot.a2.state.v1"
    assert env["source"] == "agibot-a2-test"
    assert env["seq"] == 1
    # Payload — AgibotHttpClient strips "McAction_" prefix on GetAction responses
    assert env["payload"]["a2_action"] == "DEFAULT"
    assert env["payload"]["a2_system_state"] == "Ready"
    assert env["payload"]["a2_status"] == "IN_READY"


def test_publish_state_increments_seq():
    http = FakeHttpClient(replies={
        ("McActionService", "GetAction"): _GOOD_GET_ACTION,
        ("McBaseService", "GetState"): _GOOD_GET_STATE,
    })
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.publish_state_once(fake)
    node.publish_state_once(fake)
    node.publish_state_once(fake)
    states = _extract_streams(fake, "state")
    assert [s["seq"] for s in states] == [1, 2, 3]


def test_publish_state_failure_publishes_safety_event():
    """A failed poll publishes state_read_failed on 'safety_event' (spec §11)."""
    # raises=ConnectionError makes every .post() raise → AgibotHttpClient
    # wraps it in AgibotHttpError → AgibotStatePoller.poll_once() returns None
    http = FakeHttpClient(raises=ConnectionError("refused"))
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.publish_state_once(fake)
    states = _extract_streams(fake, "state")
    events = _extract_streams(fake, "safety_event")
    assert states == []
    assert len(events) == 1
    assert events[0]["payload"]["event"] == "state_read_failed"
    assert events[0]["stream"] == "robot.safety_event"
    assert events[0]["schema"] == "robot.safety_event.v1"
    # I-4: details block must be present for triage
    assert "details" in events[0]["payload"]
    assert "consecutive_failures" in events[0]["payload"]["details"]


def test_publish_state_failure_via_bad_header():
    """A2 returns code != 0 → AgibotActionError → poll_once returns None."""
    http = FakeHttpClient(replies={
        ("McActionService", "GetAction"): {
            "header": {"code": 42, "msg": "bad", "trace_id": "t"},
        },
    })
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.publish_state_once(fake)
    events = _extract_streams(fake, "safety_event")
    assert len(events) == 1
    assert events[0]["payload"]["event"] == "state_read_failed"


# ---- watchdog tick + deadman ----


def test_watchdog_tick_no_motion_no_event():
    """Without motion active, watchdog ticks produce nothing."""
    node = _make_node()
    fake = _FakeDoraNode()
    fired = node.tick_watchdog_once(fake)
    assert fired is False
    assert _extract_streams(fake, "safety_event") == []


def test_watchdog_tick_motion_active_within_timeout_no_event():
    """Motion active but heartbeat fresh — no deadman event."""
    node = _make_node(HEARTBEAT_TIMEOUT_MS="5000")
    fake = _FakeDoraNode()
    node._watchdog.beat()
    node._watchdog.set_motion_active(True)
    fired = node.tick_watchdog_once(fake)
    assert fired is False
    assert _extract_streams(fake, "safety_event") == []


def test_deadman_publishes_safety_event():
    """When the watchdog fires, publish deadman_timeout with the prior slot holder (C-1)."""
    http = FakeHttpClient()  # SetAction call in _on_deadman returns default ok
    node = _make_node(http, HEARTBEAT_TIMEOUT_MS="100")
    fake = _FakeDoraNode()

    # Arm: claim slot + beat (C-1 fix requires slot to be claimed before the tick)
    node._claim_motion_slot("controller-A")
    node._watchdog.beat()

    # Advance the clock past the timeout by backdating _last_beat
    node._watchdog._last_beat = time.monotonic() - 1.0  # 1 s ago >> 100 ms timeout

    fired = node.tick_watchdog_once(fake)
    assert fired is True
    events = _extract_streams(fake, "safety_event")
    assert len(events) == 1
    assert events[0]["payload"]["event"] == "deadman_timeout"
    assert events[0]["stream"] == "robot.safety_event"
    assert events[0]["schema"] == "robot.safety_event.v1"
    # seq counter advances
    assert events[0]["seq"] == 1
    # C-1: controller identity must be preserved (not None)
    assert events[0]["payload"]["controller"] == "controller-A"


def test_deadman_does_not_double_fire():
    """After a deadman fires, subsequent ticks do not re-fire."""
    http = FakeHttpClient()
    node = _make_node(http, HEARTBEAT_TIMEOUT_MS="100")
    fake = _FakeDoraNode()
    node._watchdog.beat()
    node._watchdog.set_motion_active(True)
    node._watchdog._last_beat = time.monotonic() - 1.0

    node.tick_watchdog_once(fake)    # fires
    node.tick_watchdog_once(fake)    # already_fired — no second event
    events = _extract_streams(fake, "safety_event")
    assert len(events) == 1


# ---- I-1: new §11 safety events ----


def _request_envelope(
    verb: str,
    *,
    target: str = "agibot-a2-test",
    params: dict | None = None,
    request_id: str = "req-1",
    cmd_token: str | None = None,
) -> dict:
    auth: dict = {}
    if cmd_token is not None:
        auth["cmd_token"] = cmd_token
    return {
        "envelope_version": "1.0",
        "spec_version": "1.0.0",
        "verb": verb,
        "target": target,
        "request_id": request_id,
        "ts": "2026-05-21T00:00:00Z",
        "auth": auth,
        "params": params or {},
    }


def _input_event(envelope: dict) -> dict:
    return {
        "type": "INPUT",
        "id": "cmd_request",
        "value": pa.array([json.dumps(envelope)]),
    }


def test_estop_publishes_estop_triggered_safety_event():
    """robot.estop publishes estop_triggered (spec §11) with the caller's reason."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(
        _input_event(_request_envelope(
            "robot.estop", params={"reason": "user pressed button"}
        )),
        fake,
    )
    events = _extract_streams(fake, "safety_event")
    assert len(events) == 1
    assert events[0]["payload"]["event"] == "estop_triggered"
    assert events[0]["payload"]["reason"] == "user pressed button"


def test_release_control_publishes_controller_lost_when_slot_held():
    """robot.release_control by the slot holder publishes controller_lost (spec §11)."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    # Claim the slot via a motion verb (distinct request_ids per spec §7.1 UUID v4;
    # cmd_token, not request_id, identifies the controller for slot ownership).
    node.on_event(
        _input_event(_request_envelope(
            "vendor.agibot.a2.motion.set_action",
            params={"action": "RL_LOCOMOTION_DEFAULT"},
            request_id="req-claim-1",
            cmd_token="caller-A",
        )),
        fake,
    )
    fake.sent.clear()
    node.on_event(
        _input_event(_request_envelope(
            "robot.release_control",
            request_id="req-release-1",
            cmd_token="caller-A",
        )),
        fake,
    )
    events = _extract_streams(fake, "safety_event")
    assert len(events) == 1
    assert events[0]["payload"]["event"] == "controller_lost"
    assert events[0]["payload"]["controller"] == "caller-A"


def test_release_control_does_not_publish_when_no_slot():
    """release_control by a non-holder is a no-op — no safety event."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(
        _input_event(_request_envelope("robot.release_control")),
        fake,
    )
    events = _extract_streams(fake, "safety_event")
    assert events == []


def test_vendor_unreachable_published_once_on_unhealthy_flip():
    """vendor_unreachable fires exactly once when the poller flips unhealthy."""
    http = FakeHttpClient(raises=ConnectionError("refused"))
    node = _make_node(http)
    fake = _FakeDoraNode()
    # failures_to_unhealthy=5; run 6 polls to ensure we cross the threshold
    for _ in range(6):
        node.publish_state_once(fake)
    events = _extract_streams(fake, "safety_event")
    unreachable = [e for e in events if e["payload"]["event"] == "vendor_unreachable"]
    assert len(unreachable) == 1, f"expected 1 vendor_unreachable, got {len(unreachable)}"


# ---- main() ----


def test_main_is_defined_and_callable():
    """main() must be defined (not a NotImplementedError stub)."""
    import inspect
    from agibot_a2_node.node import main
    assert callable(main)
    src = inspect.getsource(main)
    assert "NotImplementedError" not in src, "main() is still a stub"
    # Verify the lazy dora import pattern is present
    assert "from dora import Node" in src
