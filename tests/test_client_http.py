"""Direct wire-format tests for AgibotHttpClient.

Pins the A2 v1.3 / MuJoCo-sim JSON shape discovered empirically and
documented in the 2026-05-20 (PM, evening) handoff:

  * Request body is the bare payload at the top level — NOT
    ``{"header": ..., "payload": ...}``.
  * ``SetAction`` wraps the payload in ``{"command": {...}}`` and the
    action enum is prefixed with ``McAction_`` on the wire.
  * ``GetAction`` response carries the (prefixed) ``action`` at the top
    level; the client strips ``McAction_`` so callers see bare enum
    values that match ``AgibotAction``.
  * ``health_check`` calls ``McBaseService/GetState`` (the actual A2
    introspection endpoint).
  * ``header.code`` may be a string or an int — both must parse.
  * The response payload is the response object's top-level fields
    minus ``header``.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import pytest

from agibot_a2_node.client.http import (
    AgibotActionError,
    AgibotHttpClient,
    AgibotHttpError,
)
from fakes import FakeHttpClient


def _last(fake: FakeHttpClient) -> Dict[str, Any]:
    return fake.posts[-1]


def _make() -> tuple[AgibotHttpClient, FakeHttpClient]:
    fake = FakeHttpClient()
    return AgibotHttpClient(client=fake), fake


# ---------- request shape ----------------------------------------------------

def test_call_sends_bare_payload_at_top_level():
    """No {header, payload} wrapping. Body is the payload itself."""
    client, fake = _make()
    client.call("McMotionService", "Whatever", {"foo": 1, "bar": "x"})
    body = _last(fake)["json"]
    assert body == {"foo": 1, "bar": "x"}
    assert "header" not in body
    assert "payload" not in body


def test_call_sends_empty_body_for_empty_payload():
    client, fake = _make()
    client.call("McActionService", "GetAction", {})
    assert _last(fake)["json"] == {}


def test_set_action_wraps_in_command_and_prefixes_mcaction():
    """SetAction body shape is {"command": {"action": "McAction_X", "ext_action": ""}}."""
    client, fake = _make()
    client.call("McActionService", "SetAction", {"action": "RL_LOCOMOTION_DEFAULT"})
    body = _last(fake)["json"]
    assert body == {"command": {"action": "McAction_RL_LOCOMOTION_DEFAULT",
                                "ext_action": ""}}


def test_set_action_preserves_already_prefixed_action():
    """If the caller passes a fully-prefixed value, don't double-prefix."""
    client, fake = _make()
    client.call("McActionService", "SetAction",
                {"action": "McAction_RL_LOCOMOTION_DEFAULT"})
    body = _last(fake)["json"]
    assert body["command"]["action"] == "McAction_RL_LOCOMOTION_DEFAULT"


def test_set_action_carries_ext_action_when_provided():
    client, fake = _make()
    client.call("McActionService", "SetAction",
                {"action": "DEFAULT", "ext_action": "custom"})
    body = _last(fake)["json"]
    assert body == {"command": {"action": "McAction_DEFAULT",
                                "ext_action": "custom"}}


# ---------- service routing --------------------------------------------------

def test_system_service_get_system_state_is_remapped_to_mcbaseservice_getstate():
    """A2 (sim + production) doesn't expose SystemService.GetSystemState.

    Translate to McBaseService/GetState so legacy callers (state poller,
    health check) keep working without each site needing to know the wire.
    """
    client, fake = _make()
    client.call("SystemService", "GetSystemState", {})
    url = _last(fake)["url"]
    assert "McBaseService/GetState" in url
    assert "SystemService" not in url


def test_motion_services_route_to_motion_host():
    client, fake = _make()
    client.call("McActionService", "GetAction", {})
    assert _last(fake)["url"].startswith("http://192.168.100.100:56322/")


def test_mcbaseservice_routes_to_motion_host():
    """McBaseService lives on the motion host alongside McActionService."""
    client, fake = _make()
    client.call("McBaseService", "GetState", {})
    assert _last(fake)["url"].startswith("http://192.168.100.100:56322/")


# ---------- response parsing -------------------------------------------------

def test_response_payload_is_top_level_minus_header():
    """A2 wire returns {"header": {...}, ...payload-fields...} not nested."""
    fake = FakeHttpClient(replies={
        ("McActionService", "GetAction"): {
            "header": {"code": 0, "trace_id": "tid-1"},
            "action": "McAction_DEFAULT",
            "ext_action": "",
        }
    })
    client = AgibotHttpClient(client=fake)
    resp = client.call("McActionService", "GetAction", {})
    # action is unprefixed for callers (handled below).
    assert resp.payload == {"action": "DEFAULT", "ext_action": ""}
    assert resp.code == 0
    assert resp.trace_id == "tid-1"


def test_get_action_strips_mcaction_prefix():
    """Callers (state poller) see bare AgibotAction values."""
    fake = FakeHttpClient(replies={
        ("McActionService", "GetAction"): {
            "header": {"code": 0},
            "action": "McAction_RL_LOCOMOTION_DEFAULT",
        }
    })
    client = AgibotHttpClient(client=fake)
    resp = client.call("McActionService", "GetAction", {})
    assert resp.payload["action"] == "RL_LOCOMOTION_DEFAULT"


def test_get_action_with_unprefixed_action_is_passed_through():
    """Defensive: if some caller already returns a bare action, don't break."""
    fake = FakeHttpClient(replies={
        ("McActionService", "GetAction"): {
            "header": {"code": 0},
            "action": "DEFAULT",
        }
    })
    client = AgibotHttpClient(client=fake)
    resp = client.call("McActionService", "GetAction", {})
    assert resp.payload["action"] == "DEFAULT"


def test_header_code_parses_string():
    """aimRT sometimes serializes header.code as a JSON string."""
    fake = FakeHttpClient(replies={
        ("McBaseService", "GetState"): {
            "header": {"code": "0", "msg": ""},
            "state": "Ready",
        }
    })
    client = AgibotHttpClient(client=fake)
    resp = client.call("McBaseService", "GetState", {})
    assert resp.code == 0
    assert resp.payload == {"state": "Ready"}


def test_header_code_nonzero_string_raises_action_error():
    fake = FakeHttpClient(replies={
        ("McActionService", "SetAction"): {
            "header": {"code": "42", "msg": "robot in OTA mode",
                       "trace_id": "tx"},
        }
    })
    client = AgibotHttpClient(client=fake)
    with pytest.raises(AgibotActionError) as exc:
        client.call("McActionService", "SetAction", {"action": "DEFAULT"})
    assert exc.value.a2_code == 42
    assert exc.value.a2_msg == "robot in OTA mode"
    assert exc.value.trace_id == "tx"


# ---------- health check -----------------------------------------------------

def test_health_check_calls_mcbaseservice_getstate():
    client, fake = _make()
    assert client.health_check() is True
    last_url = _last(fake)["url"]
    assert "McBaseService/GetState" in last_url


def test_health_check_treats_a2_action_error_as_reachable():
    fake = FakeHttpClient(replies={
        ("McBaseService", "GetState"): {
            "header": {"code": 7, "msg": "not ready"},
        }
    })
    client = AgibotHttpClient(client=fake)
    assert client.health_check() is True  # still reachable


def test_health_check_propagates_transport_failure():
    fake = FakeHttpClient(raises=ConnectionError("refused"))
    client = AgibotHttpClient(client=fake)
    with pytest.raises(AgibotHttpError):
        client.health_check()
