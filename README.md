# agibot-a2-dora-node

AgiBot A2 humanoid vendor adapter for [Dora 1.0/1.1](https://github.com/dora-rs/dora) and [ARP SDK](https://github.com/dorobot-org/arp-sdk), conforming to `SPEC-VENDOR-NODE-V1` (`vendor-spec/1`).

Exposes 22 verbs (4 common + 18 AgiBot A2 verbs across `motion.*`, `safety.*`, `bms.*`, `light.*`, `audio.*`, `system.*`, `state.*`, `diagnostics.*`) over the standard JSON wire envelope (`cmd_request`, `cmd_response`, `capabilities`, `state`, `safety_event`) with two backends:

1. **Real hardware (AgiBot A2 AimRT HTTP RPC)** — connects to the A2 motion PC (`McActionService`, `McMotionService`, `McDataService`, `McBaseService`, `HalBmsService`, `HalRgbLightService`, `HalEmergencyService`, `HDSService`) and system Orin (`TTSService`).
2. **Offline stateful fake backend (`A2_FAKE_HTTP=1`)** — zero-hardware unit testing, `arp_sdk.conformance`, and full 3-process Dora/Zenoh/MCP simulation demos.

## Quick Start: ARP SDK MCP Host (Offline Demo or Real Hardware)

```bash
# 1. Install agibot-a2-dora-node alongside arp-sdk, robot-gateway, and mcp-adapter
pip install -e .

# 2. Start the Dora 1.1 dataflow (AgiBot A2 node <-> ARP Zenoh bridge)
dora run examples/dataflow-offline-zenoh.yml

# 3. In a second terminal, start ARP's loopback MCP host
A2_MCP_TOKEN=dev-token mcp-adapter serve --config examples/host.a2.sim.json
```

The MCP host starts **fail-closed** (`latched=true`) and enforces per-verb `safety_tier` ceilings (`observe` < `safe_motion` < `full_actuation`):

- Read-only / telemetry / light / audio / diagnostics verbs (`motion.get_*`, `safety.get_*`, `bms.get_state`, `light.*`, `audio.*`, `system.get_state`, `state.get_snapshot`, `diagnostics.ping`) are `observe` (allowed even while latched).
- `motion.set_action`, `motion.set_neck`, `motion.set_hand`, and `safety.clear_alert` are `safe_motion` (allowed after `robot_vendor_rearm` under `max_safety_tier: "safe_motion"`).
- `motion.planning_move` is `full_actuation` (blocked with `SAFETY_TIER_DENIED` unless a profile explicitly opts into `max_safety_tier: "full_actuation"`).
- `robot_vendor_estop` (`robot.estop`) is `emergency_override`, immediately applying `SetAction(DEFAULT)` and latching the robot.

## Standalone Modes

```bash
# Pure Dora standalone dataflow (offline fake HTTP backend)
A2_FAKE_HTTP=1 dora run examples/dataflow-standalone.yml

# Mode C: importable AgiBot A2 HTTP client & types without Dora
python examples/client_only.py
```

## Configuration

| Env var | Config key | Default | Description |
| --- | --- | --- | --- |
| `ROBOT_ID` | `robot_id` | *(required)* | Instance ID used for `target` routing per SPEC-V1 §6.1. |
| `MOTION_HOST` | `motion_host` | `192.168.100.100` | A2 motion-PC HTTP RPC host (`Mc*` / `Hal*` services). |
| `MOTION_PORT` | `motion_port` | `56322` | A2 motion-PC HTTP RPC port. |
| `SYSTEM_HOST` | `system_host` | `192.168.100.110` | A2 system Orin HTTP RPC host (`TTSService`). |
| `SYSTEM_PORT` | `system_port` | `51011` | A2 system Orin HTTP RPC port. |
| `HEARTBEAT_TIMEOUT_MS` | `heartbeat_timeout_ms` | `1000` | Deadman watchdog timeout in milliseconds (`0` disables). |
| `A2_FAKE_HTTP` | — | `0` | Set `1` to run with the in-package stateful offline fake HTTP backend. |
| `LOG_LEVEL` | — | `INFO` | Standard Python logging level. |

## Verbs Exposed (22)

- **Common (4):** `robot.get_capabilities`, `robot.heartbeat`, `robot.estop`, `robot.release_control`
- **Motion (7):** `motion.set_action`, `motion.get_action`, `motion.planning_move`, `motion.set_neck`, `motion.get_neck`, `motion.set_hand`, `motion.get_hand`
- **Safety (3):** `safety.get_emergency`, `safety.get_alerts`, `safety.clear_alert`
- **BMS (1):** `bms.get_state`
- **Light (2):** `light.set`, `light.get`
- **Audio (2):** `audio.tts`, `audio.stop`
- **System / State / Diagnostics (3):** `system.get_state`, `state.get_snapshot`, `diagnostics.ping`

## Testing

```bash
# Offline unit suite (zero hardware required)
pytest tests/ -v
```

## License

Apache License 2.0 — see [LICENSE](LICENSE).
