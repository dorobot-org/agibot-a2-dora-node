"""Startup precondition: refuse to start AgibotBridge if A2 is unreachable.

Mirrors the Navi `ControllerGuard.check()` contract (raises
`ControllerGuardError`), but the health-check probes A2's HTTP RPC instead
of supervisorctl.
"""

from __future__ import annotations

import logging

from agibot_a2_node.client.http import AgibotHttpClient, AgibotHttpError

logger = logging.getLogger(__name__)


class ControllerGuardError(RuntimeError):
    """Raised when the controller guard startup precondition fails."""
    pass


class AgibotControllerGuard:
    def __init__(self, client: AgibotHttpClient) -> None:
        self._client = client

    def check(self) -> None:
        try:
            self._client.health_check()
        except AgibotHttpError as exc:
            raise ControllerGuardError(
                f"A2 not reachable at {exc.host}:{exc.port} — {exc}. "
                "Check LAN connectivity to the X86 PC + Orin PC."
            ) from exc
