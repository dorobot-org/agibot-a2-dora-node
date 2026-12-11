"""Tests for AgibotA2Node Motion verbs (Task 1B.7 — motion family).

vendor.agibot.a2.motion.set_action    →  McActionService/SetAction  {action, ext_action?}
vendor.agibot.a2.motion.get_action    →  McActionService/GetAction  {}
vendor.agibot.a2.motion.planning_move →  McMotionService/PlanningMove {group, target}
vendor.agibot.a2.motion.set_neck      →  McMotionService/SetNeckCommand {data: {...}}
vendor.agibot.a2.motion.get_neck      →  McDataService/GetNeckState {}
vendor.agibot.a2.motion.set_hand      →  McMotionService/SetHandCommand {data: {...}}
vendor.agibot.a2.motion.get_hand      →  McDataService/GetHandState {}

Also covers:
- Slot claiming by write verbs (set_action, planning_move, set_neck, set_hand)
- _ControllerBusyError when a different caller holds the slot
- release_control properly clears slot and calls set_motion_active(False)
- Watchdog set_motion_active(True) on first motion claim
- I-1 fix: HTTP call outside the _slot_lock
"""

from __future__ import annotations

import json
import os
from unittest.mock import MagicMock

import pyarrow as pa
import pytest

from fakes import FakeHttpClient

from agibot_a2_node.client.http import AgibotHttpClient
from agibot_a2_node.node import AgibotA2Node


# ---- test helpers ----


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


def _req(verb: str, *, params: dict | None = None, request_id: str = "req-1",
         cmd_token: str | None = None) -> dict:
    auth: dict = {}
    if cmd_token is not None:
        auth["cmd_token"] = cmd_token
    return {
        "envelope_version": "1.0",
        "spec_version": "1.0.0",
        "verb": verb,
        "target": "agibot-a2-test",
        "request_id": request_id,
        "ts": "2026-05-21T00:00:00Z",
        "auth": auth,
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


# ---- motion.set_action ----


def test_motion_set_action_ok():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.set_action",
                               params={"action": "DEFAULT"})), fake)
    r = _resp(fake)
    assert r["ok"] is True
    assert r["data"]["applied"] is True


def test_motion_set_action_wire_format():
    """SetAction must use the McAction_ wire prefix."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.set_action",
                               params={"action": "RL_LOCOMOTION_DEFAULT"})), fake)
    posts = [p for p in http.posts if "SetAction" in p["url"]]
    assert len(posts) == 1
    body = posts[0]["json"]
    assert body["command"]["action"] == "McAction_RL_LOCOMOTION_DEFAULT"


def test_motion_set_action_missing_action_returns_invalid_params():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.set_action", params={})), fake)
    r = _resp(fake)
    assert r["ok"] is False
    assert r["code"] == "INVALID_PARAMS"


def test_motion_set_action_unknown_action_returns_invalid_params():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.set_action",
                               params={"action": "NOT_A_REAL_ACTION"})), fake)
    r = _resp(fake)
    assert r["ok"] is False
    assert r["code"] == "INVALID_PARAMS"


# ---- motion.get_action ----


def test_motion_get_action_ok():
    http = FakeHttpClient(replies={
        ("McActionService", "GetAction"): {
            "header": {"code": 0, "msg": ""},
            "action": "McAction_DEFAULT",
        }
    })
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.get_action")), fake)
    r = _resp(fake)
    assert r["ok"] is True
    # AgibotHttpClient._parse_payload strips the McAction_ prefix
    assert r["data"]["action"] == "DEFAULT"


def test_motion_get_action_no_slot_claim():
    """get_action is read-only; it must NOT claim the slot."""
    http = FakeHttpClient(replies={
        ("McActionService", "GetAction"): {
            "header": {"code": 0, "msg": ""},
            "action": "McAction_DEFAULT",
        }
    })
    node = _make_node(http)
    # Artificially put a different caller in the slot
    node._slot_holder = "other-caller"
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.get_action",
                               cmd_token="my-token")), fake)
    r = _resp(fake)
    # Should succeed even though another caller holds the slot
    assert r["ok"] is True
    # Slot holder must be unchanged
    assert node._slot_holder == "other-caller"


# ---- motion.planning_move ----


def test_motion_planning_move_ok():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.planning_move",
                               params={
                                   "group": "left_arm",
                                   "target": {"type": "JOINT", "joints": [0.1, 0.2, 0.3]},
                               })), fake)
    r = _resp(fake)
    assert r["ok"] is True
    assert r["data"]["applied"] is True


def test_motion_planning_move_wire_body():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    target = {"type": "SE3", "position": [1.0, 0.0, 0.5], "orientation": [0, 0, 0, 1]}
    node.on_event(_event(_req("vendor.agibot.a2.motion.planning_move",
                               params={"group": "right_arm", "target": target})), fake)
    posts = [p for p in http.posts if "PlanningMove" in p["url"]]
    assert len(posts) == 1
    body = posts[0]["json"]
    assert body["group"] == "right_arm"
    assert body["target"]["type"] == "SE3"


def test_motion_planning_move_missing_params():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.planning_move",
                               params={"group": "left_arm"})), fake)
    r = _resp(fake)
    assert r["ok"] is False
    assert r["code"] == "INVALID_PARAMS"


# ---- motion.set_neck ----


def test_motion_set_neck_ok():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    neck_data = {
        "shake": {"position": 0.1, "velocity": 0.0, "effort": 0.0},
        "nod": {"position": -0.1, "velocity": 0.0, "effort": 0.0},
    }
    node.on_event(_event(_req("vendor.agibot.a2.motion.set_neck",
                               params={"data": neck_data})), fake)
    r = _resp(fake)
    assert r["ok"] is True
    posts = [p for p in http.posts if "SetNeckCommand" in p["url"]]
    assert len(posts) == 1
    assert posts[0]["json"]["data"]["shake"]["position"] == 0.1


def test_motion_set_neck_missing_data():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.set_neck", params={})), fake)
    r = _resp(fake)
    assert r["ok"] is False
    assert r["code"] == "INVALID_PARAMS"


# ---- motion.get_neck ----


def test_motion_get_neck_ok():
    http = FakeHttpClient(replies={
        ("McDataService", "GetNeckState"): {
            "header": {"code": 0, "msg": ""},
            "shake": {"position": 0.05},
            "nod": {"position": -0.02},
        }
    })
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.get_neck")), fake)
    r = _resp(fake)
    assert r["ok"] is True
    assert r["data"]["shake"]["position"] == 0.05


def test_motion_get_neck_no_slot_claim():
    """get_neck must not claim the slot (read-only)."""
    http = FakeHttpClient(replies={
        ("McDataService", "GetNeckState"): {"header": {"code": 0}, "shake": {}, "nod": {}}
    })
    node = _make_node(http)
    node._slot_holder = "other-caller"
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.get_neck",
                               cmd_token="my-token")), fake)
    r = _resp(fake)
    assert r["ok"] is True
    assert node._slot_holder == "other-caller"


# ---- motion.set_hand ----


def test_motion_set_hand_ok():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    hand_data = {
        "left": {"agi_hand": {"finger": {"pos": [0] * 6, "toq": [0] * 6}}}
    }
    node.on_event(_event(_req("vendor.agibot.a2.motion.set_hand",
                               params={"data": hand_data})), fake)
    r = _resp(fake)
    assert r["ok"] is True
    posts = [p for p in http.posts if "SetHandCommand" in p["url"]]
    assert len(posts) == 1
    assert "left" in posts[0]["json"]["data"]


def test_motion_set_hand_missing_data():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.set_hand", params={})), fake)
    r = _resp(fake)
    assert r["ok"] is False
    assert r["code"] == "INVALID_PARAMS"


# ---- motion.get_hand ----


def test_motion_get_hand_ok():
    http = FakeHttpClient(replies={
        ("McDataService", "GetHandState"): {
            "header": {"code": 0, "msg": ""},
            "left": {"agi_hand": {"finger": {"pos": [0.1] * 6}}},
        }
    })
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.get_hand")), fake)
    r = _resp(fake)
    assert r["ok"] is True
    assert "left" in r["data"]


# ---- Slot claiming (write-bearing verbs) ----


def test_motion_set_action_claims_slot():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.set_action",
                               params={"action": "DEFAULT"},
                               cmd_token="controller-A")), fake)
    r = _resp(fake)
    assert r["ok"] is True
    assert node._slot_holder == "controller-A"


def test_motion_slot_conflict_returns_controller_busy():
    """A different caller must get CONTROLLER_BUSY when the slot is held."""
    http = FakeHttpClient()
    node = _make_node(http)
    # First, controller-A claims the slot. Note: request_id must be UNIQUE per
    # spec §7.1 (UUID v4); the node dedups identical request_ids inside a
    # 5-minute window. cmd_token (not request_id) identifies the slot holder.
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.set_action",
                               params={"action": "DEFAULT"},
                               cmd_token="controller-A",
                               request_id="req-A")), fake)
    assert node._slot_holder == "controller-A"
    # Second, controller-B tries to claim
    fake2 = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.set_action",
                               params={"action": "DEFAULT"},
                               cmd_token="controller-B",
                               request_id="req-B")), fake2)
    r2 = _resp(fake2)
    assert r2["ok"] is False
    assert r2["code"] == "CONTROLLER_BUSY"


def test_motion_same_caller_reentrant_is_allowed():
    """The same caller may issue multiple motion verbs without CONTROLLER_BUSY."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    for i in range(3):
        node.on_event(_event(_req("vendor.agibot.a2.motion.set_action",
                                   params={"action": "DEFAULT"},
                                   cmd_token="controller-A",
                                   request_id=f"req-{i}")), fake)
    responses = [json.loads(d[0]) for port, d in fake.sent if port == "cmd_response"]
    assert all(r["ok"] for r in responses), [r["code"] for r in responses]


def test_release_control_clears_slot():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    # Claim slot (distinct request_ids per spec §7.1; cmd_token identifies the holder)
    node.on_event(_event(_req("vendor.agibot.a2.motion.set_action",
                               params={"action": "DEFAULT"},
                               cmd_token="controller-A",
                               request_id="req-claim")), fake)
    assert node._slot_holder == "controller-A"
    # Release
    node.on_event(_event(_req("robot.release_control",
                               cmd_token="controller-A",
                               request_id="req-release")), fake)
    r = _resp(fake)
    assert r["ok"] is True
    assert node._slot_holder is None


def test_release_control_calls_set_action_default():
    """release_control must send SetAction(DEFAULT) when releasing."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    # Claim (distinct request_ids per spec §7.1)
    node.on_event(_event(_req("vendor.agibot.a2.motion.set_action",
                               params={"action": "DEFAULT"},
                               cmd_token="controller-A",
                               request_id="req-claim")), fake)
    http.posts.clear()  # only care about release_control's HTTP call
    # Release
    node.on_event(_event(_req("robot.release_control",
                               cmd_token="controller-A",
                               request_id="req-release")), fake)
    set_action_posts = [p for p in http.posts if "SetAction" in p["url"]]
    assert len(set_action_posts) >= 1
    body = set_action_posts[-1]["json"]
    assert body["command"]["action"] == "McAction_DEFAULT"


# ---- Watchdog set_motion_active wiring ----


def test_watchdog_armed_on_motion_claim():
    """_claim_motion_slot must call watchdog.set_motion_active(True) on fresh claim."""
    http = FakeHttpClient()
    node = _make_node(http)
    # Replace watchdog with a mock to observe calls
    mock_wd = MagicMock()
    node._watchdog = mock_wd
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.set_action",
                               params={"action": "DEFAULT"},
                               cmd_token="ctrl-1")), fake)
    mock_wd.set_motion_active.assert_called_with(True)


def test_watchdog_disarmed_on_release_control():
    """release_control must call watchdog.set_motion_active(False) when releasing slot."""
    http = FakeHttpClient()
    node = _make_node(http)
    mock_wd = MagicMock()
    node._watchdog = mock_wd
    fake = _FakeDoraNode()
    # Claim (distinct request_ids per spec §7.1)
    node.on_event(_event(_req("vendor.agibot.a2.motion.set_action",
                               params={"action": "DEFAULT"},
                               cmd_token="ctrl-1",
                               request_id="req-claim")), fake)
    mock_wd.reset_mock()
    # Release
    node.on_event(_event(_req("robot.release_control",
                               cmd_token="ctrl-1",
                               request_id="req-release")), fake)
    mock_wd.set_motion_active.assert_called_with(False)


def test_planning_move_slot_conflict():
    """planning_move also enforces slot ownership."""
    http = FakeHttpClient()
    node = _make_node(http)
    node._slot_holder = "other-controller"
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.planning_move",
                               params={
                                   "group": "left_arm",
                                   "target": {"type": "JOINT", "joints": [0.0]},
                               },
                               cmd_token="my-controller")), fake)
    r = _resp(fake)
    assert r["ok"] is False
    assert r["code"] == "CONTROLLER_BUSY"


def test_set_neck_slot_conflict():
    http = FakeHttpClient()
    node = _make_node(http)
    node._slot_holder = "other"
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.set_neck",
                               params={"data": {}},
                               cmd_token="me")), fake)
    r = _resp(fake)
    assert r["ok"] is False
    assert r["code"] == "CONTROLLER_BUSY"


def test_set_hand_slot_conflict():
    http = FakeHttpClient()
    node = _make_node(http)
    node._slot_holder = "other"
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.motion.set_hand",
                               params={"data": {}},
                               cmd_token="me")), fake)
    r = _resp(fake)
    assert r["ok"] is False
    assert r["code"] == "CONTROLLER_BUSY"


# ---- C-1 fix: ext_action must reach the wire ----


def test_motion_set_action_with_ext_action_propagates_to_wire():
    """ext_action MUST reach the wire body (not silently dropped)."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req(
        "vendor.agibot.a2.motion.set_action",
        params={"action": "RL_LOCOMOTION_DEFAULT", "ext_action": "some_ext"},
    )), fake)
    r = _resp(fake)
    assert r["ok"] is True

    # Find the SetAction POST
    set_action_posts = [p for p in http.posts if "SetAction" in p["url"]]
    assert len(set_action_posts) >= 1
    body = set_action_posts[-1]["json"]
    assert body["command"]["action"] == "McAction_RL_LOCOMOTION_DEFAULT"
    assert body["command"]["ext_action"] == "some_ext"


# ---- I-1 fix: validation failure must not leak the slot ----


def test_motion_set_action_validation_failure_does_not_leak_slot():
    """A motion write with bad params must NOT leave the slot held."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()

    # First call: bad action string
    node.on_event(_event(_req(
        "vendor.agibot.a2.motion.set_action",
        params={"action": "NOT_A_REAL_ACTION"},
        request_id="bad-call",
    )), fake)
    bad_response = _resp(fake)
    assert bad_response["ok"] is False

    # Second call from a DIFFERENT caller (different request_id == different caller per _caller_id)
    # If the slot leaked, this should return CONTROLLER_BUSY; with the fix, it succeeds.
    fake.sent.clear()
    node.on_event(_event(_req(
        "vendor.agibot.a2.motion.set_action",
        params={"action": "RL_LOCOMOTION_DEFAULT"},
        request_id="good-call",
    )), fake)
    good_response = _resp(fake)
    assert good_response["ok"] is True, f"slot leaked: {good_response}"
