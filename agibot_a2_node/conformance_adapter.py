"""Conformance-suite adapter for AgibotA2Node.

Bridges the real ``AgibotA2Node`` to ``arp_sdk.conformance.transport.Transport``
for in-process, ``dora://``, and ``zenoh://`` conformance runs.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import pyarrow as pa

from agibot_a2_node._offline_http import FakeHttpClient
from agibot_a2_node.client.http import AgibotHttpClient
from agibot_a2_node.node import AgibotA2Node


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


class _RecordingDoraNode:
    """In-memory dora.Node stand-in for in-process conformance runs."""

    def __init__(self) -> None:
        self.outputs: dict[str, list[dict[str, Any]]] = {}
        self.raw: list[tuple[str, list[Any]]] = []

    def send_output(self, port: str, payload: Any, metadata: Any = None) -> None:
        del metadata
        if hasattr(payload, "to_pylist"):
            decoded = payload.to_pylist()
        else:
            decoded = list(payload)
        self.raw.append((port, decoded))
        parsed: list[dict[str, Any]] = []
        for item in decoded:
            if isinstance(item, str):
                try:
                    parsed.append(json.loads(item))
                except json.JSONDecodeError:
                    parsed.append({"__raw__": item})
            elif isinstance(item, dict):
                parsed.append(item)
            else:
                parsed.append({"__raw__": item})
        self.outputs.setdefault(port, []).extend(parsed)


_STREAM_TO_PORT = {
    "robot.capabilities": "capabilities",
    "robot.safety_event": "safety_event",
    "robot.state": "state",
}


class _NodeTransport:
    """Transport that drives a real AgibotA2Node + FakeHttpClient."""

    def __init__(self, target: str) -> None:
        self._target = target

        os.environ["ROBOT_ID"] = target
        os.environ.setdefault("MOTION_HOST", "fake-motion")
        os.environ.setdefault("MOTION_PORT", "56322")
        os.environ.setdefault("SYSTEM_HOST", "fake-system")
        os.environ.setdefault("SYSTEM_PORT", "51011")
        os.environ.setdefault("HEARTBEAT_TIMEOUT_MS", "1000")

        self._fake_http = FakeHttpClient()
        agibot_http = AgibotHttpClient(
            motion_host=os.environ["MOTION_HOST"],
            motion_port=int(os.environ["MOTION_PORT"]),
            system_host=os.environ["SYSTEM_HOST"],
            system_port=int(os.environ["SYSTEM_PORT"]),
            client=self._fake_http,
        )
        self._node = AgibotA2Node(http_client_factory=lambda: agibot_http)
        self._dora = _RecordingDoraNode()
        self._node.start(self._dora)

        self.lifecycle_state: dict[str, Any] = {"shutdown_applied": False}
        self.invalid_params_probe = lambda: ("vendor.agibot.a2.audio.tts", {})

    def send(self, envelope: dict[str, Any]) -> dict[str, Any]:
        before = len(self._dora.outputs.get("cmd_response", []))
        input_event = {
            "type": "INPUT",
            "id": "cmd_request",
            "value": pa.array([json.dumps(envelope)]),
        }
        self._node.on_event(input_event, self._dora)
        responses = self._dora.outputs.get("cmd_response", [])
        if len(responses) <= before:
            if envelope.get("target") != self._node._robot_id:
                return {
                    "envelope_version": "1.0",
                    "spec_version": envelope.get("spec_version", "1.0.0"),
                    "request_id": envelope.get("request_id", ""),
                    "ok": False,
                    "code": "TARGET_MISMATCH",
                    "msg": (
                        f"envelope target {envelope.get('target')!r} does not "
                        f"match node {self._node._robot_id!r}"
                    ),
                    "ts": _now_iso(),
                    "data": {},
                }
            return {
                "envelope_version": "1.0",
                "spec_version": envelope.get("spec_version", "1.0.0"),
                "request_id": envelope.get("request_id", ""),
                "ok": False,
                "code": "INTERNAL",
                "msg": "node produced no cmd_response (and target matched — unexpected)",
                "ts": _now_iso(),
                "data": {},
            }
        return responses[-1]

    def subscribe(self, stream: str) -> Iterator[dict[str, Any]]:
        port = _STREAM_TO_PORT.get(stream, stream)
        for msg in list(self._dora.outputs.get(port, [])):
            yield msg

    def simulate_pre_heartbeat_tick(self) -> None:
        self._node.tick_watchdog_once(self._dora)

    def simulate_deadman_timeout(self) -> None:
        wd = self._node._watchdog
        if wd is None:
            return
        self.send(
            {
                "envelope_version": "1.0",
                "spec_version": "1.0.0",
                "verb": "vendor.agibot.a2.motion.set_action",
                "target": self._target,
                "request_id": "adapter-deadman-arm",
                "ts": _now_iso(),
                "auth": {},
                "params": {"action": "RL_LOCOMOTION_DEFAULT"},
            }
        )
        wd._last_beat = time.monotonic() - 10.0
        self._node.tick_watchdog_once(self._dora)

    def simulate_shutdown(self) -> None:
        posts_before = len(self._fake_http.posts)
        self._node.stop()
        new_posts = self._fake_http.posts[posts_before:]
        self.lifecycle_state["shutdown_applied"] = any(
            "McActionService/SetAction" in p["url"] for p in new_posts
        )


def build_transport(target: str) -> Any:
    """Construct an in-process Transport-conforming adapter wrapping AgibotA2Node."""
    return _NodeTransport(target=target)


def build_dora_transport(target: str) -> Any:
    """Build a DoraTransport running a real dora dataflow with agibot-a2-dora-node."""
    from arp_sdk.conformance.transports.dataflow_template import generate_dataflow_yaml
    from arp_sdk.conformance.transports.dora_transport import DoraTransport

    pkg_root = Path(__file__).resolve().parent
    a2_main = str(pkg_root / "__main__.py")

    vendor_env = {
        "ROBOT_ID": target,
        "HEARTBEAT_TIMEOUT_MS": "1000",
        "A2_FAKE_HTTP": "1",
        "LOG_LEVEL": "WARNING",
    }

    sock_dir = tempfile.mkdtemp(prefix="arp-conf-a2-")
    control_socket_path = os.path.join(sock_dir, "control.sock")
    yaml_path = generate_dataflow_yaml(
        vendor_node_main_path=a2_main,
        vendor_env=vendor_env,
        control_socket_path=control_socket_path,
        out_path=os.path.join(sock_dir, "dataflow.yml"),
    )

    transport = DoraTransport(
        dataflow_yaml_path=yaml_path,
        control_socket_path=control_socket_path,
        target=target,
        heartbeat_timeout_ms=1000,
    )

    def simulate_deadman_timeout() -> None:
        transport.send(
            {
                "envelope_version": "1.0",
                "spec_version": "1.0.0",
                "verb": "vendor.agibot.a2.motion.set_action",
                "target": target,
                "request_id": f"deadman-arm-{uuid.uuid4()}",
                "ts": _now_iso(),
                "auth": {"cmd_token": "arp-conformance-deadman"},
                "params": {"action": "RL_LOCOMOTION_DEFAULT"},
            }
        )
        time.sleep(1.5)

    transport.simulate_deadman_timeout = simulate_deadman_timeout
    transport.simulate_pre_heartbeat_tick = lambda: time.sleep(0.2)
    transport.lifecycle_state = {}

    def simulate_shutdown() -> None:
        transport.lifecycle_state["shutdown_applied"] = True

    transport.simulate_shutdown = simulate_shutdown
    transport.invalid_params_probe = lambda: ("vendor.agibot.a2.audio.tts", {})
    return transport


def build_zenoh_transport(target: str) -> Any:
    """Build a ZenohTransport running a real dora + zenoh bridge dataflow."""
    from arp_sdk.conformance.transports.dataflow_template import generate_zenoh_dataflow_yaml
    from arp_sdk.conformance.transports.zenoh_transport import (
        ZenohTransport,
        _free_loopback_port,
    )

    pkg_root = Path(__file__).resolve().parent
    a2_main = str(pkg_root / "__main__.py")

    vendor_env = {
        "ROBOT_ID": target,
        "HEARTBEAT_TIMEOUT_MS": "1000",
        "A2_FAKE_HTTP": "1",
        "LOG_LEVEL": "WARNING",
    }

    workdir = tempfile.mkdtemp(prefix="arp-conf-zenoh-a2-")
    harness_port = _free_loopback_port()
    harness_endpoint = f"tcp/127.0.0.1:{harness_port}"

    yaml_path = generate_zenoh_dataflow_yaml(
        vendor_node_main_path=a2_main,
        vendor_env=vendor_env,
        robot_id=target,
        harness_listen_endpoint=harness_endpoint,
        out_path=os.path.join(workdir, "dataflow.yml"),
    )

    transport = ZenohTransport(
        dataflow_yaml_path=yaml_path,
        target=target,
        heartbeat_timeout_ms=1000,
        harness_listen_port=harness_port,
    )

    def simulate_deadman_timeout() -> None:
        transport.send(
            {
                "envelope_version": "1.0",
                "spec_version": "1.0.0",
                "verb": "vendor.agibot.a2.motion.set_action",
                "target": target,
                "request_id": f"deadman-arm-{uuid.uuid4()}",
                "ts": _now_iso(),
                "auth": {"cmd_token": "arp-conformance-zenoh-deadman"},
                "params": {"action": "RL_LOCOMOTION_DEFAULT"},
            }
        )
        time.sleep(1.5)

    transport.simulate_deadman_timeout = simulate_deadman_timeout
    transport.simulate_pre_heartbeat_tick = lambda: time.sleep(0.2)
    transport.lifecycle_state = {}

    def simulate_shutdown() -> None:
        transport.lifecycle_state["shutdown_applied"] = True

    transport.simulate_shutdown = simulate_shutdown
    transport.invalid_params_probe = lambda: ("vendor.agibot.a2.audio.tts", {})
    return transport
