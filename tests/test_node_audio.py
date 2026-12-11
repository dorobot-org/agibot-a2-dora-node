"""Tests for AgibotA2Node Audio verbs (Task 1B.7 — audio family).

vendor.agibot.a2.audio.tts   →  TTSService/PlayTTS  {text, priority?}
vendor.agibot.a2.audio.stop  →  TTSService/StopTTS  {}
"""

from __future__ import annotations

import json
import os

import pyarrow as pa

from fakes import FakeHttpClient

from agibot_a2_node.client.http import AgibotHttpClient
from agibot_a2_node.node import AgibotA2Node


# ---- test helpers ----


class _FakeDoraNode:
    def __init__(self) -> None:
        self.sent: list[tuple[str, list]] = []

    def send_output(self, port: str, payload, metadata=None):
        self.sent.append((port, payload.to_pylist()))


def _make_node(http: FakeHttpClient | None = None) -> AgibotA2Node:
    env = {
        "ROBOT_ID": "agibot-a2-test",
        "MOTION_HOST": "fake-motion",
        "MOTION_PORT": "56322",
        "SYSTEM_HOST": "fake-system",
        "SYSTEM_PORT": "51011",
        "HEARTBEAT_TIMEOUT_MS": "1000",
    }
    for k, v in env.items():
        os.environ[k] = v
    if http is not None:
        real_client = AgibotHttpClient(
            motion_host=env["MOTION_HOST"],
            motion_port=int(env["MOTION_PORT"]),
            system_host=env["SYSTEM_HOST"],
            system_port=int(env["SYSTEM_PORT"]),
            client=http,
        )
        return AgibotA2Node(http_client_factory=lambda: real_client)
    return AgibotA2Node()


def _req(verb: str, *, params: dict | None = None, request_id: str = "req-1") -> dict:
    return {
        "envelope_version": "1.0",
        "spec_version": "1.0.0",
        "verb": verb,
        "target": "agibot-a2-test",
        "request_id": request_id,
        "ts": "2026-05-21T00:00:00Z",
        "auth": {},
        "params": params or {},
    }


def _event(envelope: dict) -> dict:
    return {"type": "INPUT", "id": "cmd_request",
            "value": pa.array([json.dumps(envelope)])}


def _resp(fake: _FakeDoraNode) -> dict:
    for port, decoded in reversed(fake.sent):
        if port == "cmd_response":
            return json.loads(decoded[0])
    raise AssertionError("no cmd_response published")


# ---- audio.tts ----


def test_audio_tts_ok():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.audio.tts",
                               params={"text": "Hello world"})), fake)
    r = _resp(fake)
    assert r["ok"] is True
    assert r["data"]["applied"] is True


def test_audio_tts_hits_correct_url_and_body():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.audio.tts",
                               params={"text": "Test TTS", "priority": 1})), fake)
    posts = [p for p in http.posts if "TTSService" in p["url"] and "PlayTTS" in p["url"]]
    assert len(posts) == 1
    body = posts[0]["json"]
    assert body["text"] == "Test TTS"
    assert body["priority"] == 1


def test_audio_tts_missing_text_returns_invalid_params():
    """text param is required; missing → INVALID_PARAMS (spec §9)."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.audio.tts", params={})), fake)
    r = _resp(fake)
    assert r["ok"] is False
    assert r["code"] == "INVALID_PARAMS"


def test_audio_tts_priority_optional():
    """priority is optional — body should not include it when absent."""
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.audio.tts",
                               params={"text": "Hi"})), fake)
    posts = [p for p in http.posts if "PlayTTS" in p["url"]]
    body = posts[0]["json"]
    assert "priority" not in body


# ---- audio.stop ----


def test_audio_stop_ok():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.audio.stop")), fake)
    r = _resp(fake)
    assert r["ok"] is True
    assert r["data"]["applied"] is True


def test_audio_stop_hits_correct_url():
    http = FakeHttpClient()
    node = _make_node(http)
    fake = _FakeDoraNode()
    node.on_event(_event(_req("vendor.agibot.a2.audio.stop")), fake)
    assert any("TTSService" in p["url"] and "StopTTS" in p["url"]
               for p in http.posts)
