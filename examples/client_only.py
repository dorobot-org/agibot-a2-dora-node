#!/usr/bin/env python3
"""Mode C — direct AgiBot A2 access with no dora-rs in the loop.

Imports only `agibot_a2_node.client`, so this script works in a venv where
`dora-rs` is not installed at all. Makes one `SetAction` call and prints
the structured response.

Requires a reachable A2 (real robot or MuJoCo sim) at
$A2_MOTION_HOST:$A2_MOTION_PORT (defaults: 192.168.100.100:56322), or an
httpx-compatible stub passed via the `client=` ctor kwarg.

Usage:
    python examples/client_only.py
    A2_MOTION_HOST=10.0.0.42 A2_MOTION_PORT=56322 python examples/client_only.py
"""
from __future__ import annotations

import os
import sys

from agibot_a2_node.client import (
    AgibotAction,
    AgibotActionError,
    AgibotHttpClient,
    AgibotHttpError,
)


def main() -> int:
    motion_host = os.environ.get("A2_MOTION_HOST", "192.168.100.100")
    motion_port = int(os.environ.get("A2_MOTION_PORT", "56322"))
    print(f"connecting to A2 motion RPC at {motion_host}:{motion_port}")
    client = AgibotHttpClient(motion_host=motion_host, motion_port=motion_port)
    try:
        response = client.call(
            "McActionService",
            "SetAction",
            {"action": AgibotAction.RL_LOCOMOTION_DEFAULT.value},
        )
    except AgibotHttpError as exc:
        print(f"transport error: {exc}", file=sys.stderr)
        return 1
    except AgibotActionError as exc:
        print(
            f"vendor rejected SetAction: code={exc.a2_code} msg={exc.a2_msg!r} "
            f"trace_id={exc.trace_id!r}",
            file=sys.stderr,
        )
        return 2
    print(
        f"response code={response.code} msg={response.msg!r} "
        f"trace_id={response.trace_id!r} payload={response.payload}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
