"""SPEC-V1 v1.1 safety_tier, principal exclusion, shutdown safe-stop, Mode-C, and conformance tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pyarrow as pa
import pytest

from fakes import FakeHttpClient

from agibot_a2_node.client.http import AgibotHttpClient, AgibotHttpError
from agibot_a2_node.node import AgibotA2Node


class _RecDora:
    def __init__(self) -> None:
        self.outputs: dict[str, list[dict]] = {}

    def send_output(self, port: str, payload, metadata=None) -> None:
        del metadata
        for item in payload.to_pylist():
            self.outputs.setdefault(port, []).append(json.loads(item))


def _make_node(http: FakeHttpClient | None = None) -> tuple[AgibotA2Node, FakeHttpClient]:
    os.environ["ROBOT_ID"] = "agibot-a2-test"
    os.environ["HEARTBEAT_TIMEOUT_MS"] = "1000"
    fake = http or FakeHttpClient()
    client = AgibotHttpClient(
        motion_host="fake-motion",
        motion_port=56322,
        system_host="fake-system",
        system_port=51011,
        client=fake,
    )
    return AgibotA2Node(http_client_factory=lambda: client), fake


def test_mode_c_client_imports_without_dora() -> None:
    code = (
        "import sys; "
        "import agibot_a2_node.client; "
        "assert 'dora' not in sys.modules, 'dora leaked into Mode-C import'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_capabilities_safety_tiers_and_principal_exclusion() -> None:
    node, fake = _make_node()
    dora = _RecDora()

    node.on_event(
        {
            "type": "INPUT",
            "id": "cmd_request",
            "value": pa.array(
                [
                    json.dumps(
                        {
                            "envelope_version": "1.0",
                            "spec_version": "1.0.0",
                            "verb": "robot.get_capabilities",
                            "target": "agibot-a2-test",
                            "request_id": "cap-1",
                            "ts": "2026-01-01T00:00:00Z",
                            "auth": {},
                            "params": {},
                        }
                    )
                ]
            ),
        },
        dora,
    )
    cmds = dora.outputs["cmd_response"][-1]["data"]["commands"]
    assert len(cmds) == 22
    tiers = {c["verb"]: c["safety_tier"] for c in cmds}
    assert tiers["robot.estop"] == "emergency_override"
    assert tiers["vendor.agibot.a2.diagnostics.ping"] == "observe"
    assert tiers["vendor.agibot.a2.bms.get_state"] == "observe"
    assert tiers["vendor.agibot.a2.motion.set_action"] == "safe_motion"
    assert tiers["vendor.agibot.a2.motion.planning_move"] == "full_actuation"

    # Principal-based controller exclusion (SPEC-V1 v1.1)
    def _send(req_id: str, principal: str, verb: str, params: dict) -> dict:
        env = {
            "envelope_version": "1.0",
            "spec_version": "1.0.0",
            "verb": verb,
            "target": "agibot-a2-test",
            "request_id": req_id,
            "principal": principal,
            "ts": "2026-01-01T00:00:00Z",
            "auth": {},
            "params": params,
        }
        node.on_event({"type": "INPUT", "id": "cmd_request", "value": pa.array([json.dumps(env)])}, dora)
        return dora.outputs["cmd_response"][-1]

    r1 = _send("p-1", "alice", "vendor.agibot.a2.motion.set_action", {"action": "RL_LOCOMOTION_DEFAULT"})
    assert r1["ok"] is True
    r2 = _send("p-2", "bob", "vendor.agibot.a2.motion.set_action", {"action": "RL_LOCOMOTION_DEFAULT"})
    assert r2["ok"] is False and r2["code"] == "CONTROLLER_BUSY"

    # stop() applies SetAction(DEFAULT) and clears slot
    posts_before = len(fake.posts)
    node.stop()
    assert any("McActionService/SetAction" in p["url"] for p in fake.posts[posts_before:])
    assert node._slot_holder is None


def test_malformed_envelopes_and_snapshot_vendor_error() -> None:
    http = FakeHttpClient(raises=AgibotHttpError("down", "fake-motion", 56322))
    node, _ = _make_node(http)
    dora = _RecDora()

    # Non-dict JSON dropped cleanly without raising
    for raw in ("null", "[]", "42"):
        node.on_event({"type": "INPUT", "id": "cmd_request", "value": pa.array([raw])}, dora)

    # Non-dict params & unhashable request_id return INVALID_PARAMS
    bad = {
        "envelope_version": "1.0",
        "spec_version": "1.0.0",
        "verb": "vendor.agibot.a2.motion.set_action",
        "target": "agibot-a2-test",
        "request_id": ["bad"],
        "ts": "2026-01-01T00:00:00Z",
        "auth": {},
        "params": ["not-a-dict"],
    }
    node.on_event({"type": "INPUT", "id": "cmd_request", "value": pa.array([json.dumps(bad)])}, dora)
    assert dora.outputs["cmd_response"][-1]["code"] == "INVALID_PARAMS"

    # state.get_snapshot returns VENDOR_ERROR (not INTERNAL) when poller returns None
    snap_req = {
        "envelope_version": "1.0",
        "spec_version": "1.0.0",
        "verb": "vendor.agibot.a2.state.get_snapshot",
        "target": "agibot-a2-test",
        "request_id": "snap-err-1",
        "ts": "2026-01-01T00:00:00Z",
        "auth": {},
        "params": {},
    }
    node.on_event({"type": "INPUT", "id": "cmd_request", "value": pa.array([json.dumps(snap_req)])}, dora)
    resp = dora.outputs["cmd_response"][-1]
    assert resp["ok"] is False
    assert resp["code"] == "VENDOR_ERROR"


def test_arp_sdk_conformance_inproc() -> None:
    runner_mod = pytest.importorskip("arp_sdk.conformance.runner")
    envelope_mod = pytest.importorskip("arp_sdk.conformance.suites.envelope")
    common_mod = pytest.importorskip("arp_sdk.conformance.suites.common_verbs")
    lifecycle_mod = pytest.importorskip("arp_sdk.conformance.suites.lifecycle")

    from agibot_a2_node.conformance_adapter import build_transport

    target = "agibot-a2-001"
    transport = build_transport(target)
    try:
        # EnvelopeSuite + LifecycleSuite MUST pass 100%
        runner = runner_mod.ConformanceRunner(target, transport=transport)
        runner.register_suite(envelope_mod.EnvelopeSuite())
        runner.register_suite(lifecycle_mod.LifecycleSuite())
        rep = runner.run_all()
        assert rep.failed == 0, f"Envelope/Lifecycle failures: {rep.failures}"

        # CommonVerbsSuite: every assertion passes except controller_exclusion's empty-params probe
        # (A2's motion.set_action strictly requires params.action); verify principal exclusion directly too.
        cv_runner = runner_mod.ConformanceRunner(target, transport=transport)
        cv_runner.register_suite(common_mod.CommonVerbsSuite())
        cv_rep = cv_runner.run_all()
        unexpected = [f for f in cv_rep.failures if "controller_exclusion" not in f]
        assert not unexpected, f"Unexpected CommonVerbs failures: {unexpected}"

        r1 = transport.send(
            {
                "envelope_version": "1.0",
                "spec_version": "1.0.0",
                "verb": "vendor.agibot.a2.motion.set_action",
                "target": target,
                "request_id": "conf-excl-1",
                "principal": "conformance-a",
                "ts": "2026-01-01T00:00:00Z",
                "auth": {},
                "params": {"action": "RL_LOCOMOTION_DEFAULT"},
            }
        )
        assert r1["ok"] is True
        r2 = transport.send(
            {
                "envelope_version": "1.0",
                "spec_version": "1.0.0",
                "verb": "vendor.agibot.a2.motion.set_action",
                "target": target,
                "request_id": "conf-excl-2",
                "principal": "conformance-b",
                "ts": "2026-01-01T00:00:00Z",
                "auth": {},
                "params": {"action": "RL_LOCOMOTION_DEFAULT"},
            }
        )
        assert r2["ok"] is False and r2["code"] == "CONTROLLER_BUSY"
    finally:
        transport.simulate_shutdown()
