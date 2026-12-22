# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Frame-level tests for AutessaRedactionProcessor: audio passes through, chunks upload, the full call is finalized."""

from __future__ import annotations

import json

import httpx
import respx
from pipecat.frames.frames import (
    CancelFrame,
    ErrorFrame,
    InputAudioRawFrame,
    OutputAudioRawFrame,
    TextFrame,
    TTSAudioRawFrame,
)
from pipecat.tests.utils import SleepFrame, run_test

from autessa.redact import AsyncRedact
from pipecat_autessa_redact import AutessaRedactionProcessor, AutessaRedactionResult

BASE = "https://api.test"
DONE = {
    "itemId": "itm_call",
    "status": "COMPLETED",
    "redactedAudioUrl": "https://files.test/redacted.wav",
    "transcriptUrl": "https://files.test/transcript.json",
    "redactions": [{"type": "CARD_NUMBER", "startMs": 4000, "endMs": 9000, "channel": 0}],
}


class StepClock:
    """A clock that moves 20 ms each time it is read, like real 20 ms audio frames."""

    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        self.t += 0.02
        return self.t


def _routes(router, *, finish_status="COMPLETED"):
    routes = {
        "create": router.post(f"{BASE}/clients/call-redaction/items").mock(return_value=httpx.Response(200, json={"itemId": "itm_call", "status": "RECEIVING"})),
        "chunk": router.put(url__regex=rf"{BASE}/clients/call-redaction/items/itm_call/chunks/\d+").mock(return_value=httpx.Response(200, json={})),
        "finalize": router.post(f"{BASE}/clients/call-redaction/items/itm_call/finalize").mock(return_value=httpx.Response(200, json={"itemId": "itm_call", "status": "QUEUED"})),
        "get": router.get(f"{BASE}/clients/call-redaction/items/itm_call").mock(return_value=httpx.Response(200, json={**DONE, "status": finish_status})),
        "transcript": router.get("https://files.test/transcript.json").mock(return_value=httpx.Response(200, json={"text": "My card is [CARD_NUMBER]."})),
    }
    return routes


def _user(n=640):  # 20 ms at 16 kHz
    return InputAudioRawFrame(audio=b"\x11\x00" * (n // 2), sample_rate=16000, num_channels=1)


def _bot(n=960):  # 20 ms at 24 kHz
    return TTSAudioRawFrame(audio=b"\x22\x00" * (n // 2), sample_rate=24000, num_channels=1, context_id="ctx")


async def test_passes_frames_uploads_chunks_and_finalizes():
    results = []
    with respx.mock(assert_all_called=False) as router:
        routes = _routes(router)
        proc = AutessaRedactionProcessor(
            redact=AsyncRedact("kid:sec", base_url=BASE),
            external_id="call-42",
            language="es",
            types=["CARD_NUMBER", "CARD_CVV"],
            redact_options={"payment_segment": False},
            chunk_seconds=0.02,  # 640 bytes per chunk
            fetch_transcript=True,
            wait=True,
            on_result=results.append,
            clock=StepClock(),
        )
        frames = [_user(), _bot(), _user(), TextFrame("hello"), _bot(), _user(), SleepFrame(0.1)]
        down, _ = await run_test(proc, frames_to_send=frames)
    # every frame passes through (system audio frames may overtake data frames, as usual in Pipecat)
    kinds = [type(f).__name__ for f in down]
    assert sorted(kinds) == sorted(["InputAudioRawFrame"] * 3 + ["TTSAudioRawFrame"] * 2 + ["TextFrame", "AutessaRedactionResult"])
    assert kinds[-1] == "AutessaRedactionResult"
    # frames pass through unchanged
    assert [f for f in down if isinstance(f, InputAudioRawFrame)][0].audio == b"\x11\x00" * 320
    assert [f for f in down if isinstance(f, TextFrame)][0].text == "hello"
    assert json.loads(routes["create"].calls.last.request.content) == {
        "format": "pcm16", "sampleRateHz": 16000, "channels": 2, "externalId": "call-42", "language": "es", "types": ["CARD_NUMBER", "CARD_CVV"],
        "paymentSegment": False,
    }
    channels = [c.request.url.params["channel"] for c in routes["chunk"].calls]
    assert set(channels) == {"0", "1"}
    per_channel = {}
    for c in routes["chunk"].calls:
        ch = c.request.url.params["channel"]
        per_channel.setdefault(ch, []).append(int(c.request.url.path.rsplit("/", 1)[-1]))
    assert all(seqs == list(range(len(seqs))) for seqs in per_channel.values())  # 0, 1, 2... per channel
    assert all(len(c.request.content) <= 640 for c in routes["chunk"].calls)
    assert routes["finalize"].call_count == 1
    result = down[-1]
    assert result.status == "COMPLETED" and result.item_id == "itm_call"
    assert result.spans == [{"type": "CARD_NUMBER", "startMs": 4000, "endMs": 9000, "channel": 0}]
    assert result.transcript == {"text": "My card is [CARD_NUMBER]."}
    assert results == [result] and proc.result is result


async def test_channels_stay_aligned_in_time():
    """A late bot frame is padded with silence so both channels share one timeline."""
    uploaded = {"0": bytearray(), "1": bytearray()}
    with respx.mock(assert_all_called=False) as router:
        routes = _routes(router)
        routes["chunk"].mock(side_effect=lambda req: (uploaded[req.url.params["channel"]].extend(req.content), httpx.Response(200, json={}))[1])
        proc = AutessaRedactionProcessor(redact=AsyncRedact("kid:sec", base_url=BASE), clock=StepClock())
        frames = [_user(), _user(), _user(), _user(), OutputAudioRawFrame(audio=b"\x22\x00" * 160, sample_rate=16000, num_channels=1)]
        await run_test(proc, frames_to_send=frames + [SleepFrame(0.1)])
    # 4 user frames of 20 ms; the bot frame arrives at the 5th tick, so it starts after silence
    assert len(uploaded["0"]) == 4 * 640
    lead = len(uploaded["1"]) - 320
    assert lead >= 3 * 640 and uploaded["1"][:lead].count(0) == lead
    assert uploaded["1"].endswith(b"\x22\x00" * 160)


async def test_cancel_finalizes_without_waiting():
    with respx.mock(assert_all_called=False) as router:
        routes = _routes(router)
        proc = AutessaRedactionProcessor(redact=AsyncRedact("kid:sec", base_url=BASE), clock=StepClock())
        down, _ = await run_test(proc, frames_to_send=[_user(), SleepFrame(0.05), CancelFrame()], send_end_frame=False)
    assert routes["finalize"].call_count == 1 and routes["get"].call_count == 0
    result = [f for f in down if isinstance(f, AutessaRedactionResult)][0]
    assert result.status == "QUEUED"


async def test_end_frame_is_not_held_for_redaction_by_default():
    with respx.mock(assert_all_called=False) as router:
        routes = _routes(router)
        routes["get"].mock(side_effect=AssertionError("the default must not poll for the redacted call"))
        proc = AutessaRedactionProcessor(redact=AsyncRedact("kid:sec", base_url=BASE), clock=StepClock())
        down, _ = await run_test(proc, frames_to_send=[_user(), SleepFrame(0.05)])
    assert routes["finalize"].call_count == 1 and routes["get"].call_count == 0
    assert down[-1].status == "QUEUED" and down[-1].item_id == "itm_call"


async def test_upload_failure_never_breaks_the_call():
    with respx.mock(assert_all_called=False) as router:
        routes = _routes(router)
        routes["chunk"].mock(return_value=httpx.Response(400, json={"errors": ["Bad chunk"]}))
        proc = AutessaRedactionProcessor(redact=AsyncRedact("kid:sec", base_url=BASE), chunk_seconds=0.01, clock=StepClock())
        down, up = await run_test(
            proc,
            frames_to_send=[_user(), _user(), _user(), SleepFrame(0.1)],
            expected_down_frames=[InputAudioRawFrame, InputAudioRawFrame, InputAudioRawFrame, AutessaRedactionResult],
        )
    assert any(isinstance(f, ErrorFrame) for f in up)
    assert down[-1].status == "FAILED" and "Bad chunk" in down[-1].error
    assert routes["finalize"].call_count == 0
    if hasattr(proc._upload, "close"):  # older autessa-redact releases have none
        assert proc._upload._spool.closed


async def test_an_unreadable_result_fails_the_result_and_still_ends_the_call():
    with respx.mock(assert_all_called=False) as router:
        routes = _routes(router)
        routes["get"].mock(return_value=httpx.Response(200, json={**DONE, "redactions": "not a list"}))
        proc = AutessaRedactionProcessor(redact=AsyncRedact("kid:sec", base_url=BASE), chunk_seconds=0.01, wait=True, clock=StepClock())
        # run_test sends an EndFrame and returns only when it comes out the other side.
        down, up = await run_test(
            proc,
            frames_to_send=[_user(), _user(), _user(), SleepFrame(0.1)],
            expected_down_frames=[InputAudioRawFrame, InputAudioRawFrame, InputAudioRawFrame, AutessaRedactionResult],
        )
    assert any(isinstance(f, ErrorFrame) for f in up)
    assert down[-1].status == "FAILED" and down[-1].item_id == "itm_call"


async def test_no_audio_gives_a_failed_result():
    with respx.mock(assert_all_called=False) as router:
        _routes(router)
        proc = AutessaRedactionProcessor(redact=AsyncRedact("kid:sec", base_url=BASE))
        down, _ = await run_test(proc, frames_to_send=[TextFrame("hi"), SleepFrame(0.05)], expected_down_frames=[TextFrame, AutessaRedactionResult])
    assert down[-1].status == "FAILED" and "No audio" in down[-1].error


async def test_event_handler_fires():
    seen = []
    with respx.mock(assert_all_called=False) as router:
        _routes(router)
        proc = AutessaRedactionProcessor(redact=AsyncRedact("kid:sec", base_url=BASE), clock=StepClock())

        @proc.event_handler("on_redaction_result")
        async def on_result(processor, result):
            seen.append(result.item_id)

        await run_test(proc, frames_to_send=[_user(), SleepFrame(0.05)])
    assert seen == ["itm_call"]


async def test_missing_chunks_are_resent_from_the_spool():
    """At finalize the server reports a missing chunk; the processor sends it again from its spool file."""
    sent = {}
    with respx.mock(assert_all_called=False) as router:
        routes = _routes(router)
        routes["chunk"].mock(
            side_effect=lambda req: (sent.setdefault((req.url.params["channel"], req.url.path.rsplit("/", 1)[-1]), []).append(req.content),
                                     httpx.Response(200, json={}))[1]
        )
        routes["finalize"].mock(
            side_effect=[
                httpx.Response(422, json={"errorCode": "MISSING_CHUNKS", "missing": [{"channel": 0, "seq": 0}]}),
                httpx.Response(202, json={"itemId": "itm_call", "status": "QUEUED"}),
            ]
        )
        proc = AutessaRedactionProcessor(redact=AsyncRedact("kid:sec", base_url=BASE), chunk_seconds=0.02, wait=True, clock=StepClock())
        down, _ = await run_test(proc, frames_to_send=[_user(), _bot(), _user(), SleepFrame(0.1)])
    assert routes["finalize"].call_count == 2
    bodies = [json.loads(c.request.content) for c in routes["finalize"].calls]
    assert all(set(b["totalChunks"]) == {"0", "1"} for b in bodies)  # stereo: counted per channel
    assert len(sent[("0", "0")]) == 2 and sent[("0", "0")][0] == sent[("0", "0")][1]
    assert down[-1].status == "COMPLETED"


async def test_chunks_still_missing_fail_the_result():
    with respx.mock(assert_all_called=False) as router:
        routes = _routes(router)
        routes["finalize"].mock(
            return_value=httpx.Response(422, json={"errorCode": "MISSING_CHUNKS", "missing": [{"channel": 1, "seq": 7}]})
        )
        proc = AutessaRedactionProcessor(redact=AsyncRedact("kid:sec", base_url=BASE), clock=StepClock())
        down, up = await run_test(proc, frames_to_send=[_user(), SleepFrame(0.05)])
    assert routes["finalize"].call_count == 2
    assert down[-1].status == "FAILED" and "channel 1 seq 7" in down[-1].error
    assert any(isinstance(f, ErrorFrame) for f in up)


async def test_a_recording_that_could_not_be_assembled_reports_why():
    with respx.mock(assert_all_called=False) as router:
        routes = _routes(router)
        routes["get"].mock(
            return_value=httpx.Response(
                200, json={"itemId": "itm_call", "status": "FAILED", "errorCode": "ASSEMBLY_FAILED", "error": "The chunks could not be joined."}
            )
        )
        proc = AutessaRedactionProcessor(redact=AsyncRedact("kid:sec", base_url=BASE), chunk_seconds=0.01, wait=True, clock=StepClock())
        down, _ = await run_test(
            proc,
            frames_to_send=[_user(), _user(), _user(), SleepFrame(0.1)],
            expected_down_frames=[InputAudioRawFrame, InputAudioRawFrame, InputAudioRawFrame, AutessaRedactionResult],
        )
    assert down[-1].status == "FAILED" and down[-1].error == "The chunks could not be joined."
