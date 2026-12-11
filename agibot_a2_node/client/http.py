"""AgiBot A2 v1.3 HTTP JSON-RPC client.

Wire format (discovered empirically against the A2 MuJoCo sim — see
`docs/specs/2026-05-20-multi-robot-phone-app-design.md` and the
2026-05-20 evening handoff entry):

  POST http://{host}:{port}/rpc/aimdk.protocol.{Service}/{Method}
  Headers: Content-Type: application/json
  Body: bare payload at the top level (NOT `{header, payload}`).
        ``SetAction`` is special: body is wrapped as
        ``{"command": {"action": "McAction_<X>", "ext_action": "<...>"}}``.

Response:
  ``{"header": {"code": <int|str>, "msg": "...", "trace_id": "..."},
     <payload fields at top level>}``

Service routing on real A2:
  - McActionService / McMotionService / McBaseService live on the motion PC
    (default 192.168.100.100:56322).
  - Other services live on the system Orin (default 192.168.100.110:51011).

The legacy ``SystemService/GetSystemState`` call (which docs referenced) is
not exposed by the A2 — both the MuJoCo sim and the v1.3 firmware return
404. The client transparently remaps it to ``McBaseService/GetState`` so
existing callers (state poller, health probe) keep working.

The client is duck-typed: production wires ``httpx.Client`` via the
``client`` constructor argument; tests pass ``FakeHttpClient`` (see
``tests/agibot/fakes.py``) with the same minimal surface (``.post(url,
json=...) -> Response``-like object with ``.status_code``, ``.json()``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


# Wire-level prefix the A2 expects on action enum values.
_MC_ACTION_PREFIX = "McAction_"


class AgibotHttpError(Exception):
    """Transport-layer failure (timeout, connection refused, 5xx)."""
    def __init__(self, message: str, host: str, port: int,
                 status_code: Optional[int] = None):
        super().__init__(message)
        self.host = host
        self.port = port
        self.status_code = status_code


class AgibotActionError(Exception):
    """A2 returned response.header.code != 0."""
    def __init__(self, a2_code: int, a2_msg: str, trace_id: Optional[str]):
        super().__init__(f"[a2:{a2_code}] {a2_msg}")
        self.a2_code = a2_code
        self.a2_msg = a2_msg
        self.trace_id = trace_id


@dataclass
class AgibotResponse:
    code: int
    msg: str
    payload: Dict[str, Any]
    trace_id: Optional[str]


def _parse_header_code(raw: Any) -> int:
    """A2 sometimes serializes header.code as a JSON string (e.g. "0")."""
    if isinstance(raw, bool):  # bool is an int subclass — reject explicitly
        return -1
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        try:
            return int(raw)
        except ValueError:
            return -1
    return -1


class AgibotHttpClient:
    def __init__(
        self,
        *,
        motion_host: str = "192.168.100.100",
        motion_port: int = 56322,
        system_host: str = "192.168.100.110",
        system_port: int = 51011,
        control_source: str = "arp-agibot-a2-node",
        timeout: float = 5.0,
        client=None,  # httpx.Client or FakeHttpClient (duck-typed)
    ) -> None:
        self._motion = (motion_host, motion_port)
        self._system = (system_host, system_port)
        self._control_source = control_source
        self._timeout = timeout
        if client is None:
            try:
                import httpx
            except ImportError as exc:
                raise RuntimeError(
                    "AgibotHttpClient requires httpx. Install with: "
                    "pip install -e \".[agibot]\""
                ) from exc
            client = httpx.Client(timeout=timeout)
        self._client = client

    def _resolve_host(self, service: str) -> tuple[str, int]:
        # Motion / HAL / base services live on the X86 motion PC; system
        # services live on the Orin.
        if service.startswith("Mc"):
            return self._motion
        return self._system

    def _build_body(self, service: str, method: str,
                    payload: Dict[str, Any]) -> Dict[str, Any]:
        """Translate a logical payload into the wire body for (service, method)."""
        if service == "McActionService" and method == "SetAction":
            body = dict(payload) if payload else {}
            action = body.pop("action", "DEFAULT")
            if not action.startswith(_MC_ACTION_PREFIX):
                action = _MC_ACTION_PREFIX + action
            ext_action = body.pop("ext_action", "")
            # Any remaining fields stay alongside `command` so callers can
            # pass non-standard knobs through if needed.
            wire = {"command": {"action": action, "ext_action": ext_action}}
            wire.update(body)
            return wire
        return dict(payload) if payload else {}

    def _remap(self, service: str, method: str) -> tuple[str, str]:
        # ``SystemService/GetSystemState`` does not exist on the A2;
        # ``McBaseService/GetState`` is the real introspection endpoint.
        if service == "SystemService" and method == "GetSystemState":
            return "McBaseService", "GetState"
        return service, method

    def _parse_payload(self, service: str, method: str,
                       data: Dict[str, Any]) -> Dict[str, Any]:
        """Top-level fields minus ``header`` become the logical payload.

        For ``GetAction`` the wire ``action`` value carries the
        ``McAction_`` prefix; strip it so callers receive the bare enum
        value that matches ``AgibotAction``.
        """
        payload = {k: v for k, v in data.items() if k != "header"}
        if service == "McActionService" and method == "GetAction":
            action = payload.get("action")
            if isinstance(action, str) and action.startswith(_MC_ACTION_PREFIX):
                payload["action"] = action[len(_MC_ACTION_PREFIX):]
        return payload

    def call(self, service: str, method: str, payload: Dict[str, Any]) -> AgibotResponse:
        wire_service, wire_method = self._remap(service, method)
        host, port = self._resolve_host(wire_service)
        url = f"http://{host}:{port}/rpc/aimdk.protocol.{wire_service}/{wire_method}"
        body = self._build_body(wire_service, wire_method, payload)
        try:
            resp = self._client.post(url, json=body)
        except Exception as exc:  # noqa: BLE001
            raise AgibotHttpError(
                f"HTTP call failed: {exc}", host=host, port=port,
                status_code=None,
            ) from exc
        if resp.status_code != 200:
            raise AgibotHttpError(
                f"HTTP {resp.status_code} from {url}",
                host=host, port=port, status_code=resp.status_code,
            )
        try:
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise AgibotHttpError(
                f"non-JSON response: {exc}", host=host, port=port,
                status_code=resp.status_code,
            ) from exc
        if not isinstance(data, dict):
            raise AgibotHttpError(
                f"non-object JSON response from {url}: {type(data).__name__}",
                host=host, port=port, status_code=resp.status_code,
            )
        header = data.get("header") or {}
        code = _parse_header_code(header.get("code", 0))
        msg = str(header.get("msg") or "")
        trace_id = header.get("trace_id") or None
        if code != 0:
            raise AgibotActionError(code, msg, trace_id)
        return AgibotResponse(
            code=code, msg=msg,
            payload=self._parse_payload(wire_service, wire_method, data),
            trace_id=trace_id,
        )

    def health_check(self) -> bool:
        """Probe ``McBaseService/GetState``. Returns True on success or on
        a code-level rejection (A2 reachable); raises ``AgibotHttpError``
        on transport failure."""
        try:
            self.call("McBaseService", "GetState", {})
            return True
        except AgibotActionError:
            # Reachable but rejected — still considered reachable.
            return True

    def close(self) -> None:
        if hasattr(self._client, "close"):
            self._client.close()
