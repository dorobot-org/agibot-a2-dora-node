"""Pure-Python data types mirroring AgiBot A2 v1.3 RPC payloads.

Action enum values, system-state enums, and the AgibotConfig dataclass that
drives bridge wiring. No network dependencies.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Optional


class AgibotAction(str, enum.Enum):
    """A2 motion action set (07-01-motion_control, v1.3)."""
    DEFAULT = "DEFAULT"
    RL_JOINT_DEFAULT = "RL_JOINT_DEFAULT"
    RL_LOCOMOTION_DEFAULT = "RL_LOCOMOTION_DEFAULT"
    RL_LOCOMOTION_ARM_EXT_JOINT_SERVO = "RL_LOCOMOTION_ARM_EXT_JOINT_SERVO"
    RL_WHOLE_BODY_EXT_JOINT_SERVO = "RL_WHOLE_BODY_EXT_JOINT_SERVO"
    RL_WHOLE_BODY_EXT_ONLINE_PLANNING = "RL_WHOLE_BODY_EXT_ONLINE_PLANNING"
    PASSIVE_UPPER_BODY_JOINT_SERVO = "PASSIVE_UPPER_BODY_JOINT_SERVO"
    PASSIVE_UPPER_BODY_PLANNING_MOVE = "PASSIVE_UPPER_BODY_PLANNING_MOVE"


class AgibotSystemState(str, enum.Enum):
    STARTUP = "Startup"
    READY = "Ready"
    MANUAL = "Manual"
    MOTION_STREAM = "MotionStream"
    OTA = "OTA"
    ESTOP = "Estop"
    POWEROFF = "Poweroff"
    REBOOT = "Reboot"
    RESET = "Reset"
    SAFE = "Safe"


class AgibotSystemStatus(str, enum.Enum):
    IN_INITIAL = "IN_INITIAL"
    IN_READY = "IN_READY"
    IN_MOVE = "IN_MOVE"
    IN_ROLLBACK = "IN_ROLLBACK"
    IN_RECOVERY = "IN_RECOVERY"


@dataclass(frozen=True)
class AgibotConfig:
    """Bridge configuration: A2 host/port endpoints + control_source label."""
    motion_host: str = "192.168.100.100"
    motion_port: int = 56322   # McActionService, McMotionService
    system_host: str = "192.168.100.110"
    system_port: int = 51011   # SystemService
    system_port_migrate: int = 51056  # MigrateSystemStateSync
    control_source: str = "arp-agibot-a2-node"
    state_poll_hz: float = 1.0  # ≤ A2's broadcast-status cap per docs
    http_timeout_s: float = 5.0
    consecutive_failures_to_unhealthy: int = 5


# --- Mode mapping: unified RobotFsmMode -> AgibotAction --------------------

# This is the v1 mapping. Modes not listed here cause invalid_params.
ROBOT_FSM_TO_AGIBOT_ACTION = {
    "STAND_UP": AgibotAction.RL_LOCOMOTION_DEFAULT,
    "LIE_DOWN": AgibotAction.DEFAULT,
    "PASSIVE": AgibotAction.PASSIVE_UPPER_BODY_JOINT_SERVO,
    "SOFT_STOP": AgibotAction.DEFAULT,
    "RL_MODEL": AgibotAction.RL_WHOLE_BODY_EXT_JOINT_SERVO,
}


@dataclass
class AgibotState:
    """Snapshot assembled from GetAction + GetSystemState at the state poller."""
    action: AgibotAction = AgibotAction.DEFAULT
    system_state: AgibotSystemState = AgibotSystemState.STARTUP
    system_status: AgibotSystemStatus = AgibotSystemStatus.IN_INITIAL
    trace_id: Optional[str] = None
