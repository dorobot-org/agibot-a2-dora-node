"""AgiBot state poller — assembles AgibotState from McActionService/GetAction
+ McBaseService/GetState at 1 Hz (A2's broadcast-status RPC cap).

Data-only: the threading lives in AgibotBridge (its 1 Hz loop calls poll_once).
"""

from __future__ import annotations

import logging
from typing import Optional

from agibot_a2_node.client.http import (
    AgibotActionError,
    AgibotHttpClient,
    AgibotHttpError,
)
from agibot_a2_node.client.types import (
    AgibotAction,
    AgibotState,
    AgibotSystemState,
    AgibotSystemStatus,
)

logger = logging.getLogger(__name__)


class AgibotStatePoller:
    def __init__(
        self,
        *,
        client: AgibotHttpClient,
        failures_to_unhealthy: int = 5,
    ) -> None:
        self._client = client
        self._failures_to_unhealthy = failures_to_unhealthy
        self._consecutive_failures = 0

    def poll_once(self) -> Optional[AgibotState]:
        try:
            action_resp = self._client.call("McActionService", "GetAction", {})
            system_resp = self._client.call("McBaseService", "GetState", {})
        except (AgibotHttpError, AgibotActionError) as exc:
            self._consecutive_failures += 1
            logger.warning(
                "AgibotStatePoller poll failed (%d/%d): %s",
                self._consecutive_failures, self._failures_to_unhealthy, exc,
            )
            return None

        self._consecutive_failures = 0

        try:
            action = AgibotAction(action_resp.payload.get("action", "DEFAULT"))
        except ValueError:
            action = AgibotAction.DEFAULT
        try:
            system_state = AgibotSystemState(system_resp.payload.get("state", "Startup"))
        except ValueError:
            system_state = AgibotSystemState.STARTUP
        try:
            system_status = AgibotSystemStatus(system_resp.payload.get("status", "IN_INITIAL"))
        except ValueError:
            system_status = AgibotSystemStatus.IN_INITIAL

        return AgibotState(
            action=action,
            system_state=system_state,
            system_status=system_status,
            trace_id=action_resp.trace_id,
        )

    def is_healthy(self) -> bool:
        return self._consecutive_failures < self._failures_to_unhealthy

    def reset_health(self) -> None:
        self._consecutive_failures = 0
