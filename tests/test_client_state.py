"""Tests for AgibotStatePoller (Task 1B.4)."""

from agibot_a2_node.client.http import AgibotHttpClient
from agibot_a2_node.client.state import AgibotStatePoller
from agibot_a2_node.client.types import (
    AgibotAction,
    AgibotSystemState,
    AgibotSystemStatus,
)
from fakes import FakeHttpClient


def make_client(fake: FakeHttpClient) -> AgibotHttpClient:
    return AgibotHttpClient(client=fake)


def test_poller_assembles_state_from_get_action_and_system_state():
    # A2 wire shape: header + top-level fields (no nested payload key).
    fake = FakeHttpClient(replies={
        ("McActionService", "GetAction"): {
            "header": {"code": 0, "trace_id": "tA"},
            "action": "McAction_RL_LOCOMOTION_DEFAULT",
        },
        ("McBaseService", "GetState"): {
            "header": {"code": 0, "trace_id": "tB"},
            "state": "Ready", "status": "IN_READY",
        },
    })
    poller = AgibotStatePoller(client=make_client(fake))
    state = poller.poll_once()
    assert state is not None
    assert state.action == AgibotAction.RL_LOCOMOTION_DEFAULT
    assert state.system_state == AgibotSystemState.READY
    assert state.system_status == AgibotSystemStatus.IN_READY
    assert state.trace_id == "tA"
    assert poller.is_healthy() is True


def test_poller_treats_action_error_as_failure():
    # A2 reachable but rejects GetAction with code != 0 → AgibotHttpClient
    # raises AgibotActionError, which poll_once must catch (not propagate).
    fake = FakeHttpClient(replies={
        ("McActionService", "GetAction"): {
            "header": {"code": 42, "msg": "rejected", "trace_id": "tErr"},
        },
    })
    poller = AgibotStatePoller(client=make_client(fake), failures_to_unhealthy=2)
    assert poller.poll_once() is None
    assert poller.is_healthy() is True
    assert poller.poll_once() is None
    assert poller.is_healthy() is False


def test_poller_increments_failure_counter_on_http_error():
    fake = FakeHttpClient(raises=ConnectionError("refused"))
    poller = AgibotStatePoller(client=make_client(fake), failures_to_unhealthy=3)
    for _ in range(2):
        assert poller.poll_once() is None
        assert poller.is_healthy() is True
    assert poller.poll_once() is None
    assert poller.is_healthy() is False


def test_poller_recovers_after_successful_poll():
    fake = FakeHttpClient(raises=ConnectionError("refused"))
    poller = AgibotStatePoller(client=make_client(fake), failures_to_unhealthy=2)
    poller.poll_once(); poller.poll_once()
    assert poller.is_healthy() is False
    fake.raises = None
    fake.replies[("McActionService", "GetAction")] = {
        "header": {"code": 0, "trace_id": "t"}, "action": "McAction_DEFAULT",
    }
    fake.replies[("McBaseService", "GetState")] = {
        "header": {"code": 0, "trace_id": "t"},
        "state": "Ready", "status": "IN_READY",
    }
    state = poller.poll_once()
    assert state is not None
    assert poller.is_healthy() is True
