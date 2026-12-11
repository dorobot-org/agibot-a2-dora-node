"""In-memory stubs for the AgiBot HTTP client used in unit + contract tests.

The actual FakeHttpClient lives at agibot_a2_node._offline_http now so
that the runtime main() can inject it via A2_FAKE_HTTP=1. Re-exported
here to keep the existing tests/fakes import path working.
"""

from agibot_a2_node._offline_http import (
    FakeHttpClient,
    FakeResponse,
    _parse_url,
)

__all__ = ["FakeHttpClient", "FakeResponse", "_parse_url"]
