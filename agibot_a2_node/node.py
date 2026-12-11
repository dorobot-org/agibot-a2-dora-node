"""AgibotA2Node — dora-rs vendor adapter for AgiBot A2 humanoid.

Conforms to SPEC-VENDOR-NODE-V1: implements the four common verbs
(get_capabilities, heartbeat, estop, release_control) plus 16 vendor
verbs across motion / safety / bms / light / audio / system families.

Lifecycle (per spec §12):
  - start(): publishes the capabilities advert exactly once, then
    spawns two daemon workers (1 Hz state poll, 10 Hz watchdog tick).
  - Event loop: on_event() processes cmd_request envelopes per §7,
    dispatches to per-verb handlers, publishes cmd_response.
  - stop(): signals workers to drain.

Thread safety: three concurrent paths write to the dora node
(event-loop main, state-loop worker, watchdog-loop worker). dora's
Node.send_output is documented as thread-safe. The vendor SDK client
(httpx.Client) is also thread-safe; the test fixture FakeHttpClient
is NOT, so tests use single-threaded paths via publish_state_once and
tick_watchdog_once rather than running the workers.

Mode C (importable client without dora) lives entirely in client/;
node.py is Mode A only.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time as _time
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import pyarrow as pa

from agibot_a2_node._watchdog import HeartbeatWatchdog
from agibot_a2_node.client.http import (
    AgibotActionError,
    AgibotHttpClient,
    AgibotHttpError,
)
from agibot_a2_node.client.state import AgibotStatePoller
from agibot_a2_node.client.types import AgibotAction

logger = logging.getLogger(__name__)

NODE_VERSION = "0.1.0"
VENDOR = "agibot"
MODEL = "a2"
SUPPORTED_SPEC_MAJOR = 1
SDK_VERSION = "1.3"  # AgiBot A2 vendor SDK version

# Canonical list of advertised verbs. MUST equal the keys of self._handlers.
# A test (test_capabilities_advert_matches_handlers_dict) enforces this.
_ADVERTISED_VERBS = (
    # Common (spec §8.1)
    "robot.get_capabilities",
    "robot.heartbeat",
    "robot.estop",
    "robot.release_control",
    # Vendor — motion
    "vendor.agibot.a2.motion.set_action",
    "vendor.agibot.a2.motion.get_action",
    "vendor.agibot.a2.motion.planning_move",
    "vendor.agibot.a2.motion.set_neck",
    "vendor.agibot.a2.motion.get_neck",
    "vendor.agibot.a2.motion.set_hand",
    "vendor.agibot.a2.motion.get_hand",
    # Vendor — safety
    "vendor.agibot.a2.safety.get_emergency",
    "vendor.agibot.a2.safety.get_alerts",
    "vendor.agibot.a2.safety.clear_alert",
    # Vendor — bms
    "vendor.agibot.a2.bms.get_state",
    # Vendor — light
    "vendor.agibot.a2.light.set",
    "vendor.agibot.a2.light.get",
    # Vendor — audio
    "vendor.agibot.a2.audio.tts",
    "vendor.agibot.a2.audio.stop",
    # Vendor — system
    "vendor.agibot.a2.system.get_state",
    # Vendor — state (RPC alternative to the robot.state stream; same payload)
    "vendor.agibot.a2.state.get_snapshot",
    # Vendor — diagnostics (uptime + version, no external service hops)
    "vendor.agibot.a2.diagnostics.ping",
)

# SPEC-VENDOR-NODE-V1 v1.1: per-verb safety_tier classification.
_VERB_SAFETY_TIER: dict[str, str] = {
    # Common
    "robot.get_capabilities": "observe",
    "robot.heartbeat": "observe",
    "robot.estop": "emergency_override",
    "robot.release_control": "emergency_override",
    # Motion
    "vendor.agibot.a2.motion.set_action": "safe_motion",
    "vendor.agibot.a2.motion.get_action": "observe",
    "vendor.agibot.a2.motion.planning_move": "full_actuation",
    "vendor.agibot.a2.motion.set_neck": "safe_motion",
    "vendor.agibot.a2.motion.get_neck": "observe",
    "vendor.agibot.a2.motion.set_hand": "safe_motion",
    "vendor.agibot.a2.motion.get_hand": "observe",
    # Safety
    "vendor.agibot.a2.safety.get_emergency": "observe",
    "vendor.agibot.a2.safety.get_alerts": "observe",
    "vendor.agibot.a2.safety.clear_alert": "safe_motion",
    # BMS
    "vendor.agibot.a2.bms.get_state": "observe",
    # Light
    "vendor.agibot.a2.light.set": "observe",
    "vendor.agibot.a2.light.get": "observe",
    # Audio
    "vendor.agibot.a2.audio.tts": "observe",
    "vendor.agibot.a2.audio.stop": "observe",
    # System / State / Diagnostics
    "vendor.agibot.a2.system.get_state": "observe",
    "vendor.agibot.a2.state.get_snapshot": "observe",
    "vendor.agibot.a2.diagnostics.ping": "observe",
}


class AgibotA2Node:
    """Dora node implementing SPEC-VENDOR-NODE-V1 for an AgiBot A2.

    Constructor reads from environment (ROBOT_ID, MOTION_HOST, MOTION_PORT,
    SYSTEM_HOST, SYSTEM_PORT, HEARTBEAT_TIMEOUT_MS). Pass
    `http_client_factory` to inject a test HTTP client.
    """

    def __init__(self, http_client_factory: Optional[Callable[[], Any]] = None) -> None:
        self._robot_id = os.environ["ROBOT_ID"]
        self._motion_host = os.environ.get("MOTION_HOST", "192.168.100.100")
        self._motion_port = int(os.environ.get("MOTION_PORT", "56322"))
        self._system_host = os.environ.get("SYSTEM_HOST", "192.168.100.110")
        self._system_port = int(os.environ.get("SYSTEM_PORT", "51011"))
        heartbeat_timeout_ms = int(os.environ.get("HEARTBEAT_TIMEOUT_MS", "1000"))
        self._heartbeat_timeout_ms = heartbeat_timeout_ms

        if http_client_factory is not None:
            self._http = http_client_factory()
        else:
            self._http = AgibotHttpClient(
                motion_host=self._motion_host,
                motion_port=self._motion_port,
                system_host=self._system_host,
                system_port=self._system_port,
            )

        self._slot_lock = threading.Lock()
        self._slot_holder: Optional[str] = None

        # Spec §7.1: per-request_id dedup cache; identical responses returned
        # for duplicate request_ids within a 5-minute window. Thread-safe
        # because, in principle, the event loop can run concurrently with
        # state-loop and watchdog-loop workers (dora delivers events serially
        # in practice, but defending the invariant explicitly is cheap).
        self._dedup_cache: dict[str, tuple[float, dict]] = {}
        self._dedup_window_s = 300.0
        self._dedup_lock = threading.Lock()

        # Watchdog uses seconds; spec gives ms. 0 disables (FR-LIFE-3).
        if heartbeat_timeout_ms > 0:
            self._watchdog: Optional[HeartbeatWatchdog] = HeartbeatWatchdog(
                timeout_s=heartbeat_timeout_ms / 1000.0,
                on_timeout=self._on_deadman,
            )
        else:
            self._watchdog = None

        # S-1 (1B.7): watchdog.set_motion_active(True) is called inside
        # _claim_motion_slot() when any write-bearing motion verb claims the
        # slot; set_motion_active(False) is called in _h_release_control and
        # _on_deadman when the slot is dropped. This was a TODO in 1B.6.

        # Task 1B.9: state poller + stream counters + lifecycle state.
        # AgibotStatePoller.poll_once() calls McActionService/GetAction and
        # McBaseService/GetState (two HTTP calls per tick).
        self._state_poller = AgibotStatePoller(
            client=self._http, failures_to_unhealthy=5
        )
        self._state_seq = 0
        self._safety_seq = 0
        self._seq_lock = threading.Lock()
        # For vendor.agibot.a2.diagnostics.ping uptime reporting.
        self._start_time_monotonic = _time.monotonic()
        self._started = False
        self._stop_event = threading.Event()
        self._workers: list[threading.Thread] = []
        self._vendor_unreachable_published = False

        self._handlers: dict[str, Callable[[dict, dict, Any], dict]] = {
            "robot.get_capabilities": self._h_get_capabilities,
            "robot.heartbeat": self._h_heartbeat,
            "robot.estop": self._h_estop,
            "robot.release_control": self._h_release_control,
            # --- BMS ---
            "vendor.agibot.a2.bms.get_state": self._h_bms_get_state,
            # --- Light ---
            "vendor.agibot.a2.light.set": self._h_light_set,
            "vendor.agibot.a2.light.get": self._h_light_get,
            # --- Audio ---
            "vendor.agibot.a2.audio.tts": self._h_audio_tts,
            "vendor.agibot.a2.audio.stop": self._h_audio_stop,
            # --- System ---
            "vendor.agibot.a2.system.get_state": self._h_system_get_state,
            # --- State (RPC equivalent of the streamed robot.state payload) ---
            "vendor.agibot.a2.state.get_snapshot": self._h_state_get_snapshot,
            # --- Diagnostics (no external service hops) ---
            "vendor.agibot.a2.diagnostics.ping": self._h_diagnostics_ping,
            # --- Safety ---
            "vendor.agibot.a2.safety.get_emergency": self._h_safety_get_emergency,
            "vendor.agibot.a2.safety.get_alerts": self._h_safety_get_alerts,
            "vendor.agibot.a2.safety.clear_alert": self._h_safety_clear_alert,
            # --- Motion ---
            "vendor.agibot.a2.motion.set_action": self._h_motion_set_action,
            "vendor.agibot.a2.motion.get_action": self._h_motion_get_action,
            "vendor.agibot.a2.motion.planning_move": self._h_motion_planning_move,
            "vendor.agibot.a2.motion.set_neck": self._h_motion_set_neck,
            "vendor.agibot.a2.motion.get_neck": self._h_motion_get_neck,
            "vendor.agibot.a2.motion.set_hand": self._h_motion_set_hand,
            "vendor.agibot.a2.motion.get_hand": self._h_motion_get_hand,
        }

    # ---- dora event loop ----

    def on_event(self, event: dict[str, Any], node: Any) -> None:
        """Dora pushes one event at a time. We only act on INPUT events for cmd_request."""
        if event.get("type") != "INPUT":
            return
        if event.get("id") != "cmd_request":
            return

        value = event.get("value")
        if value is None:
            return
        try:
            decoded = value.to_pylist() if hasattr(value, "to_pylist") else list(value)
            if not decoded:
                return
            envelope = json.loads(decoded[0]) if isinstance(decoded[0], str) else decoded[0]
        except (json.JSONDecodeError, TypeError, IndexError):
            logger.exception("failed to decode cmd_request value")
            return

        if not isinstance(envelope, dict):
            logger.warning("ignoring non-object cmd_request envelope: %r", type(envelope).__name__)
            return

        # Spec §6.1: target filtering — silent drop for foreign targets
        if envelope.get("target") != self._robot_id:
            return

        # Spec §7.1: spec_version major check
        spec_version = envelope.get("spec_version", "1.0.0")
        if not _spec_major_compatible(spec_version, SUPPORTED_SPEC_MAJOR):
            response = self._error_response(
                envelope,
                "SPEC_MAJOR_MISMATCH",
                f"spec_version {spec_version!r} not compatible with 1.x.x",
            )
            self._send_response(node, response)
            return

        # Spec §7.1: request_id dedup.
        raw_req_id = envelope.get("request_id", "")
        if raw_req_id is None:
            req_id = ""
        elif isinstance(raw_req_id, str):
            req_id = raw_req_id
        else:
            self._send_response(
                node,
                self._error_response(envelope, "INVALID_PARAMS", "envelope.request_id must be a string"),
            )
            return
        if req_id:
            with self._dedup_lock:
                now = time.monotonic()
                # Opportunistic purge of expired entries.
                self._dedup_cache = {
                    k: (ts, resp)
                    for k, (ts, resp) in self._dedup_cache.items()
                    if now - ts < self._dedup_window_s
                }
                cached = self._dedup_cache.get(req_id)
                if cached is not None:
                    _, cached_response = cached
                    self._send_response(node, cached_response)
                    return

        # Dispatch
        verb = envelope.get("verb", "")
        raw_params = envelope.get("params")
        handler = self._handlers.get(verb) if isinstance(verb, str) else None
        if handler is None:
            response = self._error_response(
                envelope, "VERB_UNSUPPORTED", f"no handler for verb {verb!r}"
            )
        elif raw_params is not None and not isinstance(raw_params, dict):
            response = self._error_response(
                envelope, "INVALID_PARAMS", "envelope.params must be an object"
            )
        else:
            try:
                data = handler(raw_params or {}, envelope, node)
                response = self._ok_response(envelope, data)
            except _VendorError as exc:
                response = self._error_response(
                    envelope, "VENDOR_ERROR", exc.msg, {"vendor_code": exc.code}
                )
            except _ControllerBusyError as exc:
                response = self._error_response(envelope, "CONTROLLER_BUSY", str(exc))
            except _InvalidParamsError as exc:
                response = self._error_response(envelope, "INVALID_PARAMS", str(exc))
            except Exception as exc:  # noqa: BLE001
                logger.exception("handler for %s raised", verb)
                response = self._error_response(
                    envelope, "INTERNAL", f"{type(exc).__name__}: {exc}"
                )

        # Cache the response for spec §7.1 dedup (success OR error).
        if req_id:
            with self._dedup_lock:
                self._dedup_cache[req_id] = (time.monotonic(), response)

        self._send_response(node, response)

    # ---- common verb handlers ----

    def _h_get_capabilities(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        return self._build_capabilities_advert()

    def _h_heartbeat(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        if self._watchdog is not None:
            self._watchdog.beat()
        return {"ok": True, "deadline_ms": self._heartbeat_timeout_ms}

    def _h_estop(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        if self._watchdog is not None:
            self._watchdog.set_motion_active(False)
        with self._slot_lock:
            self._slot_holder = None
        self._invoke_set_action(AgibotAction.DEFAULT)
        reason = (params or {}).get("reason", "")
        self._publish_safety_event(dora_node, {
            "event": "estop_triggered",
            "reason": reason,
        })
        return {"applied": True}

    def _h_release_control(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        caller = _caller_id(envelope)
        should_safe_stop = False
        released_holder = None
        with self._slot_lock:
            held_by = self._slot_holder
            if held_by == caller:
                self._slot_holder = None
                should_safe_stop = True
                released_holder = held_by
        # I-1 (1B.7): HTTP call is outside the lock to avoid holding _slot_lock
        # across a blocking network call, which would block motion-verb slot
        # claims from other threads. Was a TODO in 1B.6.
        if should_safe_stop:
            if self._watchdog is not None:
                self._watchdog.set_motion_active(False)
            try:
                self._invoke_set_action(AgibotAction.DEFAULT)
            except _VendorError:
                logger.exception("safe-action on release_control failed")
            # spec §11: publish controller_lost
            self._publish_safety_event(dora_node, {
                "event": "controller_lost",
                "controller": released_holder,
            })
        # Per spec §8.1.4: no-op when caller doesn't hold; still returns applied=True
        return {"applied": True}

    # ---- helpers ----

    def _build_capabilities_advert(self) -> dict:
        return {
            "envelope_version": "1.0",
            "spec_version": "1.0.0",
            "robot_id": self._robot_id,
            "vendor": VENDOR,
            "model": MODEL,
            "sdk_version": SDK_VERSION,
            "node_version": NODE_VERSION,
            "ts": _now_iso(),
            "dof": {
                "arms": 14, "legs": 12, "waist": 3, "neck": 2,
                "hands": {"left": 6, "right": 6, "kind": "agi_hand_v1"},
            },
            "safety": {
                "heartbeat_timeout_ms": self._heartbeat_timeout_ms,
                "estop_action": "SetAction(DEFAULT)",
                "release_action": "SetAction(DEFAULT)",
            },
            "commands": [
                {"verb": v, "safety_tier": _VERB_SAFETY_TIER.get(v, "safe_motion")}
                for v in _ADVERTISED_VERBS
            ],
            "streams": [
                {
                    "name": "robot.state",
                    "schema": "vendor.agibot.a2.state.v1",
                    "rate_hz": 1.0,
                },
                {
                    "name": "robot.safety_event",
                    "schema": "robot.safety_event.v1",
                    "rate_hz": "on-event",
                },
            ],
        }

    def _invoke_set_action(self, action: AgibotAction) -> None:
        """Call McActionService.SetAction; translate vendor errors to typed exceptions."""
        try:
            self._http.call("McActionService", "SetAction", {"action": action.value})
        except AgibotActionError as exc:
            raise _VendorError(exc.a2_code, exc.a2_msg) from exc
        except AgibotHttpError as exc:
            raise _VendorError(-1, f"HTTP error: {exc}") from exc

    # ---- BMS verb handlers ----

    def _h_bms_get_state(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        resp = self._invoke_service("HalBmsService", "GetBmsState", {})
        return resp.payload

    # ---- Light verb handlers ----

    def _h_light_set(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        # Non-motion write — no slot claim needed.
        body: dict = {}
        for field in ("r", "g", "b", "brightness", "effect"):
            if field in params:
                body[field] = params[field]
        self._invoke_service("HalRgbLightService", "SetRgbLightCommand", body)
        return {"applied": True}

    def _h_light_get(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        resp = self._invoke_service("HalRgbLightService", "GetRgbLightState", {})
        return resp.payload

    # ---- Audio verb handlers ----

    def _h_audio_tts(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        # No slot claim — audio commands are unrestricted.
        body: dict = {}
        if "text" not in params:
            raise _InvalidParamsError("params.text is required for vendor.agibot.a2.audio.tts")
        body["text"] = params["text"]
        if "priority" in params:
            body["priority"] = params["priority"]
        self._invoke_service("TTSService", "PlayTTS", body)
        return {"applied": True}

    def _h_audio_stop(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        self._invoke_service("TTSService", "StopTTS", {})
        return {"applied": True}

    # ---- Safety verb handlers ----

    def _h_safety_get_emergency(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        resp = self._invoke_service("HalEmergencyService", "GetEmergencyState", {})
        return resp.payload

    def _h_safety_get_alerts(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        resp = self._invoke_service("HDSService", "GetAlertList", {})
        return resp.payload

    def _h_safety_clear_alert(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        if "alert_id" not in params:
            raise _InvalidParamsError("params.alert_id is required for vendor.agibot.a2.safety.clear_alert")
        self._invoke_service("HDSService", "ClearAlert", {"alert_id": params["alert_id"]})
        return {"applied": True}

    # ---- Motion verb handlers ----

    def _h_motion_set_action(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        # Validate FIRST (I-1 fix: slot claim must not happen before validation)
        action_str = params.get("action")
        if not action_str:
            raise _InvalidParamsError("missing 'action'")
        try:
            action = AgibotAction(action_str)
        except ValueError:
            raise _InvalidParamsError(f"unknown action {action_str!r}")

        # Slot claim AFTER validation (I-1 fix)
        caller = _caller_id(envelope)
        self._claim_motion_slot(caller)

        payload: dict = {"action": action.value}
        ext_action = params.get("ext_action")
        if ext_action is not None:
            payload["ext_action"] = ext_action

        # Use _invoke_service to forward the full payload (including ext_action).
        # _invoke_set_action only forwards `action`; that helper is kept for
        # _h_estop and _on_deadman where ext_action is never set.
        self._invoke_service("McActionService", "SetAction", payload)
        return {"applied": True}

    def _h_motion_get_action(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        # Read-only — no slot claim needed.
        resp = self._invoke_service("McActionService", "GetAction", {})
        return resp.payload

    def _h_motion_planning_move(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        # Validate FIRST (I-1 fix: slot claim must not happen before validation)
        group = params.get("group")
        if not group:
            raise _InvalidParamsError("missing 'group'")
        target = params.get("target")
        if not target:
            raise _InvalidParamsError("missing 'target'")

        # Slot claim AFTER validation (I-1 fix)
        caller = _caller_id(envelope)
        self._claim_motion_slot(caller)

        self._invoke_service("McMotionService", "PlanningMove", {"group": group, "target": target})
        return {"applied": True}

    def _h_motion_set_neck(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        # Validate FIRST (I-1 fix: slot claim must not happen before validation)
        if "data" not in params:
            raise _InvalidParamsError("params.data is required for vendor.agibot.a2.motion.set_neck")

        # Slot claim AFTER validation (I-1 fix)
        caller = _caller_id(envelope)
        self._claim_motion_slot(caller)

        self._invoke_service("McMotionService", "SetNeckCommand", {"data": params["data"]})
        return {"applied": True}

    def _h_motion_get_neck(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        # Read-only — no slot claim needed.
        resp = self._invoke_service("McDataService", "GetNeckState", {})
        return resp.payload

    def _h_motion_set_hand(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        # Validate FIRST (I-1 fix: slot claim must not happen before validation)
        if "data" not in params:
            raise _InvalidParamsError("params.data is required for vendor.agibot.a2.motion.set_hand")

        # Slot claim AFTER validation (I-1 fix)
        caller = _caller_id(envelope)
        self._claim_motion_slot(caller)

        self._invoke_service("McMotionService", "SetHandCommand", {"data": params["data"]})
        return {"applied": True}

    def _h_motion_get_hand(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        # Read-only — no slot claim needed.
        resp = self._invoke_service("McDataService", "GetHandState", {})
        return resp.payload

    # ---- System verb handlers ----

    def _h_system_get_state(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        # NOTE: SystemService/GetSystemState does NOT exist on the A2.
        # AgibotHttpClient._remap() transparently translates
        # SystemService/GetSystemState → McBaseService/GetState, but we call
        # McBaseService/GetState directly to avoid the extra indirection.
        resp = self._invoke_service("McBaseService", "GetState", {})
        return resp.payload

    # ---- State snapshot (RPC alternative to the robot.state stream) ----

    def _h_state_get_snapshot(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        """Return the current robot.state payload as an RPC response.

        Same shape as the streamed `robot.state` envelope's payload —
        wire-normalized enum strings, so clients can rely on `a2_action`,
        `a2_system_state`, `a2_status` matching their enum tables.
        Useful for RPC-only clients (e.g. TB REST WAN) that can't tap
        the state stream.
        """
        state = self._state_poller.poll_once()
        if state is None:
            # Surface a structured error so callers can distinguish
            # "vendor unreachable" from a transient bug.
            raise _VendorError(-1, "vendor poll_once returned None (vendor unreachable?)")
        return {
            "a2_action": state.action.value,
            "a2_system_state": state.system_state.value,
            "a2_status": state.system_status.value,
            "a2_trace_id": state.trace_id or "",
        }

    # ---- Diagnostics ping ----

    def _h_diagnostics_ping(self, params: dict, envelope: dict, dora_node: Any) -> dict:
        """Trivial health check — no external vendor service calls.

        Returns vendor identity + uptime + a server-side timestamp so
        clients can measure WAN round-trip latency end-to-end.
        """
        return {
            "ok": True,
            "vendor": "agibot",
            "model": MODEL,
            "sdk_version": SDK_VERSION,
            "node_version": NODE_VERSION,
            "uptime_s": round(_time.monotonic() - self._start_time_monotonic, 3),
            "server_ts_ms": int(_time.time() * 1000),
            "echo": params.get("echo"),  # any caller-provided round-trip token
        }

    # ---- slot / watchdog helpers ----

    def _claim_motion_slot(self, caller: str) -> None:
        """Claim the controller slot for `caller`.

        Raises _ControllerBusyError if a different caller already holds the slot.
        Activates the watchdog (set_motion_active=True) on a fresh claim so
        the heartbeat lapse → safe-stop path is armed. No-op if caller already
        holds (re-entrant commands from the same controller are fine).

        The HTTP call that follows MUST be issued AFTER this method returns,
        i.e. outside any lock — this method only touches _slot_lock briefly.
        """
        with self._slot_lock:
            held_by = self._slot_holder
            if held_by is None:
                self._slot_holder = caller
            elif held_by != caller:
                raise _ControllerBusyError(
                    f"controller slot held by {held_by!r}; caller {caller!r} must wait"
                )
            # If held_by == caller, re-entrant call — already armed; nothing to do.
            newly_claimed = (held_by is None)
        if self._watchdog is not None:
            if newly_claimed:
                self._watchdog.set_motion_active(True)
            self._watchdog.beat()

    # ---- invoke helpers ----

    def _invoke_service(self, service: str, method: str, payload: dict) -> Any:
        """Generic helper: call (service, method) and translate errors to typed exceptions."""
        try:
            return self._http.call(service, method, payload)
        except AgibotActionError as exc:
            raise _VendorError(exc.a2_code, exc.a2_msg) from exc
        except AgibotHttpError as exc:
            raise _VendorError(-1, f"HTTP error: {exc}") from exc

    def _on_deadman(self) -> None:
        if self._watchdog is not None:
            self._watchdog.set_motion_active(False)
        with self._slot_lock:
            self._slot_holder = None
        try:
            self._http.call(
                "McActionService", "SetAction", {"action": AgibotAction.DEFAULT.value}
            )
        except Exception:  # noqa: BLE001
            logger.exception("deadman safe-stop apply failed")

    # ---- Task 1B.9 lifecycle: start / stop / state stream / watchdog ----

    def start(self, dora_node: Any) -> None:
        """Publish capabilities advert (spec §12.1) and start background workers.

        Idempotent: a second call is a no-op. Must be called before the
        event loop begins consuming cmd_request events.
        """
        if self._started:
            return
        # Spec §12.1: publish capabilities advert exactly once on init.
        advert = self._build_capabilities_advert()
        dora_node.send_output("capabilities", pa.array([json.dumps(advert)]))
        # Start background workers (daemon so they don't block process exit).
        self._stop_event.clear()
        self._workers = [
            threading.Thread(
                target=self._state_loop,
                args=(dora_node,),
                name="agibot-a2-state-loop",
                daemon=True,
            ),
            threading.Thread(
                target=self._watchdog_loop,
                args=(dora_node,),
                name="agibot-a2-watchdog-loop",
                daemon=True,
            ),
        ]
        for t in self._workers:
            t.start()
        self._started = True

    def stop(self) -> None:
        """Apply safe-stop, disarm watchdog/slot, and drain background workers."""
        if self._watchdog is not None:
            self._watchdog.set_motion_active(False)
        with self._slot_lock:
            self._slot_holder = None
        try:
            self._http.call(
                "McActionService", "SetAction", {"action": AgibotAction.DEFAULT.value}
            )
        except Exception:  # noqa: BLE001
            logger.exception("shutdown safe-stop apply failed")
        self._stop_event.set()
        for t in self._workers:
            t.join(timeout=2.0)
        self._workers = []
        self._started = False

    def publish_state_once(self, dora_node: Any) -> None:
        """One-shot state poll + publish. Exposed for deterministic testing.

        Used internally by the periodic poller thread. Tests can call this
        directly to verify state-publish behavior without threads.

        On successful poll: publishes a §7.3 stream envelope on 'state'.
        On failed poll: publishes a state_read_failed safety event on
        'safety_event' (spec §11).
        """
        state = self._state_poller.poll_once()
        if state is None:
            self._publish_safety_event(dora_node, {
                "event": "state_read_failed",
                "details": {
                    "consecutive_failures": self._state_poller._consecutive_failures,
                    "is_healthy": self._state_poller.is_healthy(),
                },
            })
            # spec §11: emit vendor_unreachable once per unhealthy episode
            if not self._state_poller.is_healthy() and not self._vendor_unreachable_published:
                self._publish_safety_event(dora_node, {
                    "event": "vendor_unreachable",
                    "details": {"consecutive_failures": self._state_poller._consecutive_failures},
                })
                self._vendor_unreachable_published = True
            return
        # Successful poll — reset the gate so a future failure can re-emit
        if self._vendor_unreachable_published:
            self._vendor_unreachable_published = False
        payload = {
            "a2_action": state.action.value,
            "a2_system_state": state.system_state.value,
            "a2_status": state.system_status.value,
            "a2_trace_id": state.trace_id or "",
        }
        self._publish_state(dora_node, payload)

    def tick_watchdog_once(self, dora_node: Any) -> bool:
        """One-shot watchdog tick. Exposed for deterministic testing.

        Returns True if the watchdog fired on this tick (deadman timeout
        detected). On fire, _on_deadman is called (safe-stop + slot clear)
        and a deadman_timeout safety event is published to dora_node.

        C-1 fix: snapshot the slot holder BEFORE calling tick() because
        _on_deadman (called from inside tick()) clears _slot_holder; reading
        it afterward would always yield None.
        """
        if self._watchdog is None:
            return False
        # Snapshot before tick() — _on_deadman clears the slot when fired.
        with self._slot_lock:
            holder_before_tick = self._slot_holder
        fired = self._watchdog.tick()
        if fired:
            self._publish_safety_event(dora_node, {
                "event": "deadman_timeout",
                "controller": holder_before_tick,
            })
        return fired

    def _publish_state(self, dora_node: Any, payload: dict) -> None:
        with self._seq_lock:
            self._state_seq += 1
            seq = self._state_seq
        envelope = _stream_envelope(
            source=self._robot_id,
            stream="robot.state",
            schema="vendor.agibot.a2.state.v1",
            seq=seq,
            payload=payload,
        )
        dora_node.send_output("state", pa.array([json.dumps(envelope)]))

    def _publish_safety_event(self, dora_node: Any, payload: dict) -> None:
        with self._seq_lock:
            self._safety_seq += 1
            seq = self._safety_seq
        envelope = _stream_envelope(
            source=self._robot_id,
            stream="robot.safety_event",
            schema="robot.safety_event.v1",
            seq=seq,
            payload=payload,
        )
        dora_node.send_output("safety_event", pa.array([json.dumps(envelope)]))

    def _state_loop(self, dora_node: Any) -> None:
        """State poller worker thread — 1 Hz (A2 broadcast-status cap)."""
        poll_period_s = 1.0
        while not self._stop_event.wait(poll_period_s):
            try:
                self.publish_state_once(dora_node)
            except Exception:
                logger.exception("state publish loop failed")

    def _watchdog_loop(self, dora_node: Any) -> None:
        """Watchdog tick worker thread — 10 Hz."""
        tick_period_s = 0.1
        while not self._stop_event.wait(tick_period_s):
            try:
                self.tick_watchdog_once(dora_node)
            except Exception:
                logger.exception("watchdog tick loop failed")

    def _ok_response(self, request: dict, data: dict) -> dict:
        response: dict[str, Any] = {
            "envelope_version": "1.0",
            "spec_version": request.get("spec_version", "1.0.0"),
            "request_id": request.get("request_id", ""),
            "ok": True,
            "code": "0",
            "msg": "",
            "ts": _now_iso(),
            "data": data,
        }
        trace = request.get("trace_id")
        if trace is not None:
            response["trace_id"] = trace
        return response

    def _error_response(
        self,
        request: dict,
        code: str,
        msg: str,
        extra_data: Optional[dict] = None,
    ) -> dict:
        response: dict[str, Any] = {
            "envelope_version": "1.0",
            "spec_version": request.get("spec_version", "1.0.0"),
            "request_id": request.get("request_id", ""),
            "ok": False,
            "code": code,
            "msg": msg,
            "ts": _now_iso(),
            "data": dict(extra_data) if extra_data else {},
        }
        trace = request.get("trace_id")
        if trace is not None:
            response["trace_id"] = trace
        return response

    def _send_response(self, node: Any, response: dict) -> None:
        node.send_output("cmd_response", pa.array([json.dumps(response)]))


# ---- internal exception types ----


class _VendorError(Exception):
    """Vendor SDK rejected the call; maps to spec code VENDOR_ERROR."""

    def __init__(self, code: int, msg: str) -> None:
        super().__init__(msg)
        self.code = code
        self.msg = msg


class _ControllerBusyError(Exception):
    """Slot held by another caller; maps to spec code CONTROLLER_BUSY."""


class _InvalidParamsError(Exception):
    """Bad/missing params; maps to spec code INVALID_PARAMS."""


# ---- module helpers ----


def _spec_major_compatible(spec_version: str, supported_major: int) -> bool:
    try:
        major = int(spec_version.split(".", 1)[0])
    except (AttributeError, ValueError):
        return False
    return major == supported_major


def _caller_id(envelope: dict) -> str:
    """Identity of the request's caller for slot-ownership purposes.

    Honors SPEC-V1 v1.1 top-level `principal` first, then `auth.cmd_token`,
    falling back to `request_id`.
    """
    principal = envelope.get("principal")
    if isinstance(principal, str) and principal.strip():
        return principal.strip()
    auth = envelope.get("auth") or {}
    if isinstance(auth, dict) and auth.get("cmd_token"):
        return str(auth["cmd_token"])
    return str(envelope.get("request_id", ""))


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _stream_envelope(
    *, source: str, stream: str, schema: str, seq: int, payload: dict
) -> dict:
    """Build a §7.3 stream envelope."""
    return {
        "envelope_version": "1.0",
        "spec_version": "1.0.0",
        "source": source,
        "stream": stream,
        "schema": schema,
        "seq": seq,
        "ts": _now_iso(),
        "payload": payload,
    }


def main() -> None:
    """Dora-rs entry point (Task 1B.9).

    Publishes capabilities advert on init (spec §12.1), spawns background
    workers (state-loop 1 Hz, watchdog-loop 10 Hz), then runs the dora
    event loop processing cmd_request events.

    Honors A2_FAKE_HTTP=1 to construct AgibotA2Node with an offline
    FakeHttpClient (wrapped inside AgibotHttpClient so the ``.call()``
    contract still holds) instead of opening real HTTP sockets against
    192.168.100.100. Used for conformance runs (no A2 reachable) and
    offline Mode B demos. Parallels UNITREE_G1_DISABLE_DDS=1 (G1) and
    UNITREE_GO2_DISABLE_DDS=1 (Go2).

    dora.Node is imported lazily so client/-only (Mode C) imports do not
    trigger a dora dependency. pyarrow is already imported at module top
    (used by _send_response) so that constraint is already satisfied.
    """
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))

    http_client_factory = None
    if os.environ.get("A2_FAKE_HTTP", "0") == "1":
        from agibot_a2_node._offline_http import FakeHttpClient  # noqa: PLC0415

        def _build_offline_http() -> AgibotHttpClient:
            # Wrap FakeHttpClient inside AgibotHttpClient so the node's
            # ``self._http.call(service, method, payload)`` path goes through
            # the full wire-format translation (SetAction prefixing, remap,
            # header parsing). This mirrors the inproc adapter.
            motion_host = os.environ.get("MOTION_HOST", "fake-motion")
            motion_port = int(os.environ.get("MOTION_PORT", "56322"))
            system_host = os.environ.get("SYSTEM_HOST", "fake-system")
            system_port = int(os.environ.get("SYSTEM_PORT", "51011"))
            return AgibotHttpClient(
                motion_host=motion_host,
                motion_port=motion_port,
                system_host=system_host,
                system_port=system_port,
                client=FakeHttpClient(),
            )

        http_client_factory = _build_offline_http
        logger.info("A2_FAKE_HTTP=1 — using offline FakeHttpClient")

    node_impl = AgibotA2Node(http_client_factory=http_client_factory)
    from dora import Node  # lazy — Mode C-safe; dora not needed in client/  # noqa: PLC0415
    dora_node = Node()
    try:
        node_impl.start(dora_node)
        for event in dora_node:
            node_impl.on_event(event, dora_node)
    finally:
        node_impl.stop()
