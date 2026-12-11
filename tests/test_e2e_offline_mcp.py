"""End-to-end 3-process AgiBot A2 offline closed loop:
  Process 1: dora run (agibot-a2-dora-node [A2_FAKE_HTTP=1] <-> arp_sdk.conformance.zenoh_bridge_node)
  Process 2: mcp-adapter serve --config host.a2.sim.json (vendor-spec/1 loopback HTTP)
  Process 3: real MCP ClientSession verifying discovery (22 verbs), fail-closed latch,
             observe-while-latched, rearm, safety_tier ceiling (motion.planning_move denied),
             motion.set_action -> get_action state transition, e-stop SetAction(DEFAULT) + re-latch,
             and clean SIGTERM teardown.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

_VENV_BIN = str(Path(sys.executable).parent)
DORA_BIN = (
    shutil.which("dora", path=_VENV_BIN)
    or shutil.which("dora")
    or str(Path.home() / ".cargo/bin/dora")
)
HAS_E2E_DEPS = (
    Path(DORA_BIN).is_file()
    and shutil.which("mcp-adapter", path=_VENV_BIN) is not None
)


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _terminate_proc(proc: subprocess.Popen, timeout: float = 8.0) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=5.0)


@pytest.mark.skipif(not HAS_E2E_DEPS, reason="requires dora binary and arp-sdk mcp-adapter")
def test_e2e_three_process_a2_offline_dora_zenoh_mcp(tmp_path: Path) -> None:
    httpx = pytest.importorskip("httpx")
    yaml = pytest.importorskip("yaml")
    mcp_sess = pytest.importorskip("mcp.client.session")
    mcp_http = pytest.importorskip("mcp.client.streamable_http")
    pytest.importorskip("arp_sdk.conformance.zenoh_bridge_node")

    asyncio.run(
        _run_e2e(
            tmp_path,
            httpx=httpx,
            yaml=yaml,
            ClientSession=mcp_sess.ClientSession,
            streamable_http_client=mcp_http.streamable_http_client,
        )
    )


async def _run_e2e(tmp_path: Path, *, httpx, yaml, ClientSession, streamable_http_client) -> None:
    zenoh_port = _free_loopback_port()
    zenoh_endpoint = f"tcp/127.0.0.1:{zenoh_port}"
    python_exe = sys.executable
    mcp_adapter_bin = str(Path(python_exe).parent / "mcp-adapter")

    dataflow = {
        "nodes": [
            {
                "id": "zenoh_bridge",
                "path": python_exe,
                "args": "-m arp_sdk.conformance.zenoh_bridge_node",
                "env": {
                    "ROBOT_ID": "agibot-a2-001",
                    "ZENOH_LISTEN_ENDPOINT": zenoh_endpoint,
                    "ZENOH_BRIDGE_CAPABILITIES_REPUBLISH_S": "0.3",
                    "LOG_LEVEL": "INFO",
                },
                "inputs": {
                    "cmd_response": "agibot_a2/cmd_response",
                    "capabilities": "agibot_a2/capabilities",
                    "state": "agibot_a2/state",
                    "safety_event": "agibot_a2/safety_event",
                },
                "outputs": ["cmd_request"],
            },
            {
                "id": "agibot_a2",
                "path": python_exe,
                "args": "-m agibot_a2_node",
                "env": {
                    "ROBOT_ID": "agibot-a2-001",
                    "A2_FAKE_HTTP": "1",
                    "HEARTBEAT_TIMEOUT_MS": "1500",
                    "LOG_LEVEL": "INFO",
                },
                "inputs": {"cmd_request": "zenoh_bridge/cmd_request"},
                "outputs": ["cmd_response", "capabilities", "state", "safety_event"],
            },
        ]
    }
    dataflow_path = tmp_path / "dataflow-offline-zenoh.yml"
    dataflow_path.write_text(yaml.safe_dump(dataflow, sort_keys=False))

    profile = {
        "schema": "vendor-spec/1",
        "robot_id": "agibot-a2-001",
        "vendor": "agibot",
        "model": "a2",
        "simulation": True,
        "endpoint": {
            "transport": "zenoh",
            "connect_to": [zenoh_endpoint],
            "key_prefix": "robot/agibot-a2-001",
        },
        "heartbeat_interval_s": 0.3,
        "heartbeat_timeout_s": 1.5,
        "call_timeout_s": 5.0,
        "max_safety_tier": "safe_motion",
    }
    (tmp_path / "a2-offline.profile.json").write_text(json.dumps(profile, indent=2))

    host_cfg = {
        "vendor_profiles": ["a2-offline.profile.json"],
        "principals": [{"subject": "operator", "token_env": "A2_MCP_TOKEN"}],
        "grants": [
            {
                "principal": "operator",
                "robot_glob": "agibot-a2-*",
                "verb_allow": ["robot.*", "vendor.agibot.a2.*"],
            }
        ],
        "mcp": {
            "transport": "http",
            "host": "127.0.0.1",
            "port": 0,
            "mount_path": "/mcp",
            "allow_rearm": True,
            "keepalive_idle_s": None,
        },
    }
    host_cfg_path = tmp_path / "host.a2.sim.json"
    host_cfg_path.write_text(json.dumps(host_cfg, indent=2))

    clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    clean_env["A2_MCP_TOKEN"] = "e2e-a2-secret-token"

    dora_log = (tmp_path / "dora.log").open("w")
    dora_proc = subprocess.Popen(
        [DORA_BIN, "run", str(dataflow_path)],
        env=clean_env,
        stdout=dora_log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    mcp_proc: subprocess.Popen | None = None
    try:
        mcp_proc = subprocess.Popen(
            [mcp_adapter_bin, "serve", "--config", str(host_cfg_path)],
            env=clean_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )

        mcp_url = None
        deadline = time.monotonic() + 15.0
        assert mcp_proc.stderr is not None
        while time.monotonic() < deadline:
            line = await asyncio.to_thread(mcp_proc.stderr.readline)
            if not line:
                if mcp_proc.poll() is not None:
                    raise AssertionError(f"mcp-adapter exited early with rc={mcp_proc.returncode}")
                await asyncio.sleep(0.05)
                continue
            line = line.strip()
            if line.startswith("{"):
                payload = json.loads(line)
                if "mcp" in payload:
                    mcp_url = payload["mcp"]
                    break
        assert mcp_url is not None, "mcp-adapter did not announce readiness URL"

        async with httpx.AsyncClient(headers={"Authorization": "Bearer e2e-a2-secret-token"}) as http:
            async with streamable_http_client(mcp_url, http_client=http) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    # 1. Discover agibot-a2-001 online with 22 verbs, latched=True
                    disc_val = None
                    for _ in range(100):
                        res = await session.call_tool("robot_vendor_discover", {})
                        assert res.isError is False
                        robots = res.structuredContent["value"]
                        if robots and robots[0]["online"]:
                            disc_val = robots[0]
                            break
                        await asyncio.sleep(0.1)
                    assert disc_val is not None, f"A2 never came online; dora log:\n{(tmp_path / 'dora.log').read_text()}"
                    assert disc_val["robot_id"] == "agibot-a2-001"
                    assert disc_val["latched"] is True
                    assert len(disc_val["commands"]) == 22

                    # 2. Observe verbs allowed while latched
                    ping = await session.call_tool(
                        "robot_vendor_invoke",
                        {"robot_id": "agibot-a2-001", "verb": "vendor.agibot.a2.diagnostics.ping", "params": {"echo": "a2-ok"}},
                    )
                    assert ping.isError is False
                    assert ping.structuredContent["value"]["echo"] == "a2-ok"

                    # 3. Motion blocked while latched
                    blocked = await session.call_tool(
                        "robot_vendor_invoke",
                        {
                            "robot_id": "agibot-a2-001",
                            "verb": "vendor.agibot.a2.motion.set_action",
                            "params": {"action": "RL_LOCOMOTION_DEFAULT"},
                        },
                    )
                    assert blocked.isError is True
                    assert blocked.structuredContent["error"]["code"] == "STOP_LATCHED"

                    # 4. Rearm clears latch
                    rearm = await session.call_tool(
                        "robot_vendor_rearm",
                        {"robot_id": "agibot-a2-001", "reason": "e2e_rearm"},
                    )
                    assert rearm.isError is False
                    assert rearm.structuredContent["value"]["latched"] is False

                    # 5. full_actuation verb (motion.planning_move) blocked under max_safety_tier="safe_motion"
                    denied = await session.call_tool(
                        "robot_vendor_invoke",
                        {
                            "robot_id": "agibot-a2-001",
                            "verb": "vendor.agibot.a2.motion.planning_move",
                            "params": {"group": "left_arm", "target": [0.0] * 7},
                        },
                    )
                    assert denied.isError is True
                    assert denied.structuredContent["error"]["code"] == "SAFETY_TIER_DENIED"

                    # 6. motion.set_action updates stateful offline A2 action -> get_action confirms
                    set_act = await session.call_tool(
                        "robot_vendor_invoke",
                        {
                            "robot_id": "agibot-a2-001",
                            "verb": "vendor.agibot.a2.motion.set_action",
                            "params": {"action": "RL_LOCOMOTION_DEFAULT"},
                        },
                    )
                    assert set_act.isError is False
                    got_act = await session.call_tool(
                        "robot_vendor_invoke",
                        {"robot_id": "agibot-a2-001", "verb": "vendor.agibot.a2.motion.get_action", "params": {}},
                    )
                    assert got_act.isError is False
                    assert got_act.structuredContent["value"]["action"] == "RL_LOCOMOTION_DEFAULT"

                    # 7. E-stop resets action to DEFAULT, re-latches, and blocks subsequent motion
                    es = await session.call_tool(
                        "robot_vendor_estop",
                        {"robot_id": "agibot-a2-001", "reason": "e2e_estop"},
                    )
                    assert es.isError is False
                    assert es.structuredContent["value"]["latched"] is True

                    after_es = await session.call_tool(
                        "robot_vendor_invoke",
                        {"robot_id": "agibot-a2-001", "verb": "vendor.agibot.a2.motion.get_action", "params": {}},
                    )
                    assert after_es.isError is False
                    assert after_es.structuredContent["value"]["action"] == "DEFAULT"

                    blocked2 = await session.call_tool(
                        "robot_vendor_invoke",
                        {
                            "robot_id": "agibot-a2-001",
                            "verb": "vendor.agibot.a2.motion.set_action",
                            "params": {"action": "RL_LOCOMOTION_DEFAULT"},
                        },
                    )
                    assert blocked2.isError is True
                    assert blocked2.structuredContent["error"]["code"] == "STOP_LATCHED"
    finally:
        if mcp_proc is not None:
            _terminate_proc(mcp_proc)
        _terminate_proc(dora_proc)
        dora_log.close()
