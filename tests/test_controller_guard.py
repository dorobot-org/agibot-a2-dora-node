import pytest

from agibot_a2_node.controller_guard import AgibotControllerGuard, ControllerGuardError
from agibot_a2_node.client.http import AgibotHttpClient
from fakes import FakeHttpClient


def make_client(fake: FakeHttpClient) -> AgibotHttpClient:
    return AgibotHttpClient(client=fake)


def test_guard_passes_when_a2_reachable():
    fake = FakeHttpClient()
    guard = AgibotControllerGuard(client=make_client(fake))
    guard.check()  # does not raise


def test_guard_raises_when_a2_unreachable():
    fake = FakeHttpClient(raises=ConnectionError("refused"))
    guard = AgibotControllerGuard(client=make_client(fake))
    with pytest.raises(ControllerGuardError, match="A2 not reachable"):
        guard.check()


def test_guard_treats_a2_action_error_as_reachable():
    # A2 reachable but rejected — still considered "alive enough" for startup.
    # Health check now probes McBaseService/GetState (A2 v1.3 wire).
    fake = FakeHttpClient(replies={
        ("McBaseService", "GetState"): {
            "header": {"code": 1, "msg": "permission denied", "trace_id": "x"},
        }
    })
    guard = AgibotControllerGuard(client=make_client(fake))
    guard.check()  # does not raise
