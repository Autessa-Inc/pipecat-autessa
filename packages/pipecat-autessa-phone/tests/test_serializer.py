# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Tests for the Autessa phone serializer and helpers (no network, no real calls)."""

from __future__ import annotations

import base64
import json

import pytest
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    InputAudioRawFrame,
    InputDTMFFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    OutputTransportMessageFrame,
    TextFrame,
)

from pipecat_autessa_phone import (
    AutessaCall,
    AutessaCallError,
    AutessaFrameSerializer,
    AutessaPhoneErrorFrame,
    AutessaPhoneTransport,
    TRANSFER_NOT_ALLOWED,
    hangup_frame,
    mark_frame,
    read_start,
    transfer_frame,
)

START = {
    "event": "start",
    "callId": "call_1",
    "numberId": "num_1",
    "from": "+15555550123",
    "to": "+14155550142",
    "sampleRateHz": 8000,
    "encoding": "mulaw",
    "auth": "ws-secret",
}


class FakeWebSocket:
    def __init__(self, messages):
        self.messages = list(messages)

    async def receive_text(self):
        return self.messages.pop(0)


class FakeSetup:
    audio_in_sample_rate = 16000


def _one(result):
    """The one result, or None. Pipecat 1.19 and later wraps what a serializer returns in a list."""
    if not isinstance(result, list):
        return result
    assert len(result) <= 1
    return result[0] if result else None


async def _serialize(s, frame):
    return _one(await s.serialize(frame))


async def _deserialize(s, data):
    return _one(await s.deserialize(data))


async def _serializer(**params):
    s = AutessaFrameSerializer(
        AutessaCall("call_1", "num_1", "+15555550123", "+14155550142", 8000, START),
        AutessaFrameSerializer.InputParams(**params),
    )
    await s.setup(FakeSetup())
    return s


async def test_read_start_checks_auth():
    call = await read_start(FakeWebSocket([json.dumps(START)]), auth_secret="ws-secret")
    assert (call.call_id, call.from_number, call.to_number, call.sample_rate) == ("call_1", "+15555550123", "+14155550142", 8000)
    with pytest.raises(AutessaCallError, match="auth"):
        await read_start(FakeWebSocket([json.dumps(START)]), auth_secret="other")
    with pytest.raises(AutessaCallError, match="Not an Autessa call"):
        await read_start(FakeWebSocket(["hello"]))
    with pytest.raises(AutessaCallError, match="No start"):
        await read_start(FakeWebSocket([json.dumps({"event": "dtmf", "digit": "1"})] * 5))


async def test_caller_audio_becomes_pcm_at_pipeline_rate():
    s = await _serializer()
    ulaw = bytes([0xFF]) * 160  # 20 ms of mu-law silence at 8 kHz
    msg = json.dumps({"event": "media", "seq": 1, "payloadB64": base64.b64encode(ulaw).decode()})
    frames = [await _deserialize(s, msg) for _ in range(10)]  # the resampler holds back the first ~100 ms
    frame = [f for f in frames if f is not None][0]
    assert isinstance(frame, InputAudioRawFrame)
    assert frame.sample_rate == 16000 and frame.num_channels == 1
    assert len(frame.audio) > 0


async def test_dtmf_and_unknown_messages():
    s = await _serializer()
    frame = await _deserialize(s, json.dumps({"event": "dtmf", "digit": "5"}))
    assert isinstance(frame, InputDTMFFrame) and frame.button.value == "5"
    assert await _deserialize(s, json.dumps({"event": "dtmf", "digit": "x"})) is None
    assert await _deserialize(s, json.dumps({"event": "mark", "name": "greeting-done"})) is None  # playback reached it
    assert await _deserialize(s, "not json") is None
    assert await _deserialize(s, json.dumps({"event": "stop", "reason": "caller hung up"})) is None


async def test_bot_audio_becomes_media():
    s = await _serializer()
    pcm = b"\x00\x10" * 320  # 20 ms at 16 kHz
    outs = [await _serialize(s, OutputAudioRawFrame(audio=pcm, sample_rate=16000, num_channels=1)) for _ in range(10)]
    out = json.loads([o for o in outs if o][0])
    assert out["event"] == "media"
    assert len(base64.b64decode(out["payloadB64"])) > 0


async def test_controls():
    s = await _serializer()
    assert json.loads(await _serialize(s, InterruptionFrame())) == {"event": "clear"}
    assert json.loads(await _serialize(s, transfer_frame("+15555550199"))) == {"event": "transfer", "to": "+15555550199"}
    assert json.loads(await _serialize(s, mark_frame("greeting-done"))) == {"event": "mark", "name": "greeting-done"}
    assert await _serialize(s, TextFrame("not sent")) is None
    assert json.loads(await _serialize(s, EndFrame())) == {"event": "hangup"}
    assert await _serialize(s, CancelFrame()) is None  # only hang up once


async def test_hangup_frame_counts_as_hangup_and_end_can_be_quiet():
    s = await _serializer()
    assert json.loads(await _serialize(s, hangup_frame())) == {"event": "hangup"}
    assert await _serialize(s, EndFrame()) is None
    quiet = await _serializer(hang_up_on_end=False)
    assert await _serialize(quiet, EndFrame()) is None


async def test_transfer_refused_reaches_the_llm_context_and_callback():
    seen = []

    async def on_error(event):
        seen.append(event)

    s = AutessaFrameSerializer(
        AutessaCall("call_1", "num_1", None, None, 8000, START), AutessaFrameSerializer.InputParams(), on_error=on_error
    )
    await s.setup(FakeSetup())
    raw = json.dumps({"event": "error", "code": "TRANSFER_NOT_ALLOWED", "message": "That number is not on the transfer list.", "to": "+15555550199"})
    frame = await _deserialize(s, raw)
    assert isinstance(frame, AutessaPhoneErrorFrame)
    from pipecat.frames.frames import LLMMessagesAppendFrame

    assert isinstance(frame, LLMMessagesAppendFrame) and frame.run_llm is True
    assert frame.code == TRANSFER_NOT_ALLOWED and frame.transfer_not_allowed
    assert frame.error_message == "That number is not on the transfer list."
    note = frame.messages[0]
    assert note["role"] == "system" and "+15555550199" in note["content"] and "still on the line" in note["content"]
    assert [e.code for e in seen] == [TRANSFER_NOT_ALLOWED] and seen[0].transfer_not_allowed
    # the call goes on: audio still flows, and nothing hangs up
    assert await _serialize(s, InterruptionFrame()) is not None
    assert s._hung_up is False


async def test_other_errors_are_noted_without_running_the_llm():
    s = await _serializer(error_role="user")
    frame = await _deserialize(s, json.dumps({"event": "error", "code": "RATE_LIMITED", "message": "Slow down."}))
    assert isinstance(frame, AutessaPhoneErrorFrame) and not frame.transfer_not_allowed
    assert frame.run_llm is False and frame.messages[0]["role"] == "user" and "RATE_LIMITED" in frame.messages[0]["content"]
    quiet = await _serializer(run_llm_on_transfer_refused=False)
    refused = await _deserialize(quiet, json.dumps({"event": "error", "code": "TRANSFER_NOT_ALLOWED"}))
    assert refused.run_llm is False and "was not allowed" in refused.messages[0]["content"]


async def test_rtvi_messages_are_not_sent():
    s = await _serializer()
    assert await _serialize(s, OutputTransportMessageFrame(message={"label": "rtvi-ai", "type": "x"})) is None


async def test_start_message_fills_call_when_missing():
    s = AutessaFrameSerializer()
    await s.setup(FakeSetup())
    assert await _deserialize(s, json.dumps(START)) is None
    assert s.call.call_id == "call_1"


def test_transport_factory_builds_fastapi_transport():
    from starlette.websockets import WebSocket

    scope = {"type": "websocket", "path": "/call", "headers": [], "query_string": b""}

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        return None

    ws = WebSocket(scope, receive, send)
    call = AutessaCall("call_1", "num_1", None, None, 8000, START)
    transport = AutessaPhoneTransport(ws, call, audio_out_sample_rate=16000)
    assert type(transport).__name__ == "FastAPIWebsocketTransport"
    assert isinstance(transport._params.serializer, AutessaFrameSerializer)
    assert transport._params.audio_in_enabled and transport._params.audio_out_enabled
    refused = []
    with_cb = AutessaPhoneTransport(ws, call, on_error=refused.append)
    assert with_cb._params.serializer._on_error is not None


async def test_audio_uses_no_deprecated_pipecat_helpers():
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        # Pipecat 1.19 asks serializers to return lists. Earlier versions, which we support, can't take one.
        warnings.filterwarnings("ignore", message=r".*serialize\(\) -> ", category=DeprecationWarning)
        s = await _serializer()
        media = json.dumps({"event": "media", "seq": 1, "payloadB64": base64.b64encode(bytes([0xFF]) * 160).decode()})
        for _ in range(10):
            await _deserialize(s, media)
            await _serialize(s, OutputAudioRawFrame(audio=b"\x00\x10" * 320, sample_rate=16000, num_channels=1))


class SpyResampler:
    def __init__(self):
        self.resets = 0
        self.rates = []

    async def resample(self, audio, in_rate, out_rate):
        self.rates.append((in_rate, out_rate))
        return audio

    async def reset(self):
        self.resets += 1


async def test_interruption_drops_bot_audio_held_in_the_resampler():
    from pipecat_autessa_phone import serializer as mod

    s = await _serializer()
    s._out = spy = SpyResampler()
    await _serialize(s, OutputAudioRawFrame(audio=b"\x00\x10" * 320, sample_rate=16000, num_channels=1))
    assert json.loads(await _serialize(s, InterruptionFrame())) == {"event": "clear"}
    assert spy.resets == (1 if mod._g711 is not None else 0)


async def test_bot_audio_at_a_new_rate_starts_a_new_resampler():
    from pipecat_autessa_phone import serializer as mod

    if mod._g711 is None:
        pytest.skip("Pipecat before 1.16 resamples inside its own mu-law helper")
    s = await _serializer()
    s._out = first = SpyResampler()
    await _serialize(s, OutputAudioRawFrame(audio=b"\x00\x10" * 320, sample_rate=16000, num_channels=1))
    await _serialize(s, OutputAudioRawFrame(audio=b"\x00\x10" * 480, sample_rate=24000, num_channels=1))
    assert first.rates == [(16000, 8000)]
    assert s._out is not first
