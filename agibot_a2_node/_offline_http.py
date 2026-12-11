"""Offline FakeHttpClient — stateful stand-in for conformance runs and Mode B demos.

Records POSTs and tracks basic A2 action / light / neck / hand state when no
explicit ``replies`` override is registered for a ``(service, method)`` pair.
Activated via ``A2_FAKE_HTTP=1`` in ``main()``; also re-exported from ``tests/fakes.py``.

Mode C SAFETY: pure stdlib only (no httpx, no dora).
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class FakeResponse:
    status_code: int = 200
    _payload: Any = field(default_factory=dict)

    def json(self) -> Any:
        return self._payload


@dataclass
class FakeHttpClient:
    """Records POSTs and answers from `replies` or stateful offline defaults."""

    posts: List[Dict[str, Any]] = field(default_factory=list)
    replies: Dict[tuple[str, str], Dict[str, Any]] = field(default_factory=dict)
    raises: Optional[BaseException] = None
    _action: str = "McAction_DEFAULT"
    _light: Dict[str, Any] = field(default_factory=lambda: {"r": 0, "g": 255, "b": 0, "brightness": 50})
    _neck: Dict[str, Any] = field(default_factory=lambda: {"yaw": 0.0, "pitch": 0.0})
    _hand: Dict[str, Any] = field(default_factory=lambda: {"left": [0.0] * 6, "right": [0.0] * 6})
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def post(self, url: str, json: Optional[Dict[str, Any]] = None) -> FakeResponse:
        if self.raises is not None:
            raise self.raises
        with self._lock:
            self.posts.append({"url": url, "json": json})
            service, method = _parse_url(url)
            if (service, method) in self.replies:
                return FakeResponse(status_code=200, _payload=self.replies[(service, method)])
            hdr = {"code": 0, "msg": "", "trace_id": "fake-trace"}
            if service == "McActionService" and method == "SetAction":
                cmd = (json or {}).get("command") or {}
                if isinstance(cmd, dict) and cmd.get("action"):
                    self._action = str(cmd["action"])
                return FakeResponse(status_code=200, _payload={"header": hdr})
            if service == "McActionService" and method == "GetAction":
                return FakeResponse(status_code=200, _payload={"header": hdr, "action": self._action})
            if service == "McBaseService" and method == "GetState":
                return FakeResponse(
                    status_code=200,
                    _payload={"header": hdr, "state": "Ready", "status": "IN_READY"},
                )
            if service == "HalRgbLightService" and method == "SetRgbLightCommand":
                if isinstance(json, dict):
                    self._light.update(json)
                return FakeResponse(status_code=200, _payload={"header": hdr})
            if service == "HalRgbLightService" and method == "GetRgbLightState":
                return FakeResponse(status_code=200, _payload={"header": hdr, **self._light})
            if service == "McMotionService" and method == "SetNeckCommand":
                if isinstance(json, dict) and isinstance(json.get("data"), dict):
                    self._neck = dict(json["data"])
                return FakeResponse(status_code=200, _payload={"header": hdr})
            if service == "McDataService" and method == "GetNeckState":
                return FakeResponse(status_code=200, _payload={"header": hdr, "data": dict(self._neck)})
            if service == "McMotionService" and method == "SetHandCommand":
                if isinstance(json, dict) and isinstance(json.get("data"), dict):
                    self._hand = dict(json["data"])
                return FakeResponse(status_code=200, _payload={"header": hdr})
            if service == "McDataService" and method == "GetHandState":
                return FakeResponse(status_code=200, _payload={"header": hdr, "data": dict(self._hand)})
            if service == "HalBmsService" and method == "GetBmsState":
                return FakeResponse(status_code=200, _payload={"header": hdr, "soc": 92, "voltage": 51.2})
            if service == "HalEmergencyService" and method == "GetEmergencyState":
                return FakeResponse(status_code=200, _payload={"header": hdr, "active": False})
            if service == "HDSService" and method == "GetAlertList":
                return FakeResponse(status_code=200, _payload={"header": hdr, "alerts": []})
            return FakeResponse(status_code=200, _payload={"header": hdr})

    def close(self) -> None:
        pass


def _parse_url(url: str) -> tuple[str, str]:
    after_rpc = url.split("/rpc/", 1)[-1]
    service_seg, _, method = after_rpc.partition("/")
    service = service_seg.replace("aimdk.protocol.", "")
    return service, method
