"""Mode-C importable client surface for AgiBot A2.

Direct vendor-SDK access without dora-rs. Apps that don't need a dora
dataflow can `from agibot_a2_node.client import AgibotHttpClient`
and drive the A2 directly.
"""

from agibot_a2_node.client.http import (
    AgibotHttpClient,
    AgibotHttpError,
    AgibotActionError,
    AgibotResponse,
)
from agibot_a2_node.client.types import (
    AgibotAction,
    AgibotSystemState,
    AgibotSystemStatus,
    AgibotConfig,
    AgibotState,
    ROBOT_FSM_TO_AGIBOT_ACTION,
)
from agibot_a2_node.client.state import AgibotStatePoller

__all__ = [
    "AgibotHttpClient",
    "AgibotHttpError",
    "AgibotActionError",
    "AgibotResponse",
    "AgibotAction",
    "AgibotSystemState",
    "AgibotSystemStatus",
    "AgibotConfig",
    "AgibotState",
    "ROBOT_FSM_TO_AGIBOT_ACTION",
    "AgibotStatePoller",
]
