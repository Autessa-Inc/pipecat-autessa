# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Frame-level tests for AutessaCallGrader, with mocked HTTP (no network)."""

from __future__ import annotations

import asyncio
import json

import httpx
import respx
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    ErrorFrame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    TextFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.tests.utils import SleepFrame, run_test

from autessa.evals import AsyncEvals
from pipecat_autessa_evals import AutessaCallGrade, AutessaCallGrader, grade_transcript, to_turns

BASE = "https://api.test"
INSTRUCTIONS = "You book dental cleanings."
GRADED = {"passed": True, "expectedOutcomeVerdict": {"rating": "MET"}}


def _said(text: str) -> TranscriptionFrame:
    return TranscriptionFrame(text=text, user_id="caller", timestamp="2026-01-01T00:00:00Z")


def _reply(*pieces: str) -> list:
    return [LLMFullResponseStartFrame(), *[LLMTextFrame(p) for p in pieces], LLMFullResponseEndFrame()]


def _grader(**kw) -> AutessaCallGrader:
    return AutessaCallGrader(evals=AsyncEvals("kid:sec", base_url=BASE), agent_instructions=INSTRUCTIONS, **kw)


async def test_grades_the_call_at_the_end_and_passes_frames():
    results = []
    with respx.mock() as router:
        route = router.post(f"{BASE}/clients/evaluations/grade").mock(return_value=httpx.Response(200, json=GRADED))
        grader = _grader(expected_outcome="A booked cleaning.", external_id="call-7", on_result=results.append)
        frames = [
            TTSSpeakFrame("Hi, this is the dental office."),
            _said("I need a cleaning"),
            _said("next Tuesday."),
            *_reply("Tuesday at ", "10 works. ", "Booked!"),
            TextFrame("other"),
        ]
        down, _ = await run_test(grader, frames_to_send=frames)
    body = json.loads(route.calls.last.request.content)
    assert body["agentInstructions"] == INSTRUCTIONS
    assert body["expectedOutcome"] == "A booked cleaning."
    assert body["externalId"] == "call-7"
    assert body["turns"] == [
        {"role": "ASSISTANT", "content": "Hi, this is the dental office."},
        {"role": "USER", "content": "I need a cleaning next Tuesday."},
        {"role": "ASSISTANT", "content": "Tuesday at 10 works. Booked!"},
    ]
    # the grade is delivered to the callback, not sent down the pipeline
    assert not any(isinstance(f, AutessaCallGrade) for f in down)
    assert len(results) == 1 and results[0].passed is True
    assert results[0].grade.expected_outcome_verdict.rating == "MET"
    assert grader.result is results[0]
    # every frame still goes downstream
    assert sum(isinstance(f, LLMTextFrame) for f in down) == 3
    assert sum(isinstance(f, TranscriptionFrame) for f in down) == 2
    assert any(isinstance(f, TTSSpeakFrame) for f in down)


async def test_user_tap_feeds_the_same_transcript():
    with respx.mock() as router:
        route = router.post(f"{BASE}/clients/evaluations/grade").mock(return_value=httpx.Response(200, json=GRADED))
        grader = _grader()
        frames = [_said("Do you have Friday?"), *_reply("Yes, 2 pm.")]
        await run_test(Pipeline([grader.user(), grader]), frames_to_send=frames)
    turns = json.loads(route.calls.last.request.content)["turns"]
    # the grader sees the transcription too, but leaves it to the tap: counted once
    assert turns == [{"role": "USER", "content": "Do you have Friday?"}, {"role": "ASSISTANT", "content": "Yes, 2 pm."}]
    assert grader.result is not None and grader.result.passed is True


async def test_interrupted_reply_is_kept_as_far_as_it_got():
    with respx.mock() as router:
        route = router.post(f"{BASE}/clients/evaluations/grade").mock(return_value=httpx.Response(200, json=GRADED))
        frames = [
            _said("Book me in."),
            LLMFullResponseStartFrame(),
            LLMTextFrame("Sure, which "),
            InterruptionFrame(),
            _said("Monday."),
            *_reply("Monday it is."),
        ]
        await run_test(_grader(), frames_to_send=frames)
    assert json.loads(route.calls.last.request.content)["turns"] == [
        {"role": "USER", "content": "Book me in."},
        {"role": "ASSISTANT", "content": "Sure, which"},
        {"role": "USER", "content": "Monday."},
        {"role": "ASSISTANT", "content": "Monday it is."},
    ]


async def test_server_error_still_ends_the_call_with_a_result():
    with respx.mock() as router:
        router.post(f"{BASE}/clients/evaluations/grade").mock(return_value=httpx.Response(400, json={"errors": ["bad"]}))
        grader = _grader()
        await run_test(grader, frames_to_send=[_said("Hello?")])
    grade = grader.result
    assert grade is not None and grade.passed is None and "Could not grade" in grade.error


async def test_timeout_gives_a_result():
    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200, json=GRADED)

    with respx.mock(assert_all_called=False) as router:
        router.post(f"{BASE}/clients/evaluations/grade").mock(side_effect=slow)
        grader = _grader(timeout=0.05)
        await run_test(grader, frames_to_send=[_said("Hello?")])
    grade = grader.result
    assert grade is not None and grade.passed is None and "longer than" in grade.error


async def test_empty_call_is_not_sent():
    with respx.mock(assert_all_called=False) as router:
        route = router.post(f"{BASE}/clients/evaluations/grade").mock(return_value=httpx.Response(200, json=GRADED))
        grader = _grader()
        _, up = await run_test(grader, frames_to_send=[TextFrame("x")])
    assert not route.called
    assert not any(isinstance(f, ErrorFrame) for f in up)
    assert grader.result is not None and grader.result.error == "Nothing was said on the call."


async def test_cancel_grades_in_the_background():
    results = []
    with respx.mock() as router:
        router.post(f"{BASE}/clients/evaluations/grade").mock(return_value=httpx.Response(200, json=GRADED))
        grader = _grader(on_result=results.append)
        down, _ = await run_test(
            grader, frames_to_send=[_said("Hi"), *_reply("Hello."), SleepFrame(0.05), CancelFrame()], send_end_frame=False
        )
        grade = await grader.wait()
    assert grade is not None and grade.passed is True
    assert results == [grade]
    assert not any(isinstance(f, AutessaCallGrade) for f in down)


class _EndWatcher(FrameProcessor):
    """Notes whether the grade was ready when the EndFrame came through."""

    def __init__(self, grader: AutessaCallGrader) -> None:
        super().__init__()
        self.grader = grader
        self.grade_ready_at_end: bool | None = None

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if isinstance(frame, EndFrame):
            self.grade_ready_at_end = self.grader.result is not None
        await self.push_frame(frame, direction)


async def test_end_frame_goes_on_before_the_grade_and_cleanup_waits_for_it():
    async def slow(request):
        await asyncio.sleep(0.3)
        return httpx.Response(200, json=GRADED)

    results = []
    with respx.mock() as router:
        router.post(f"{BASE}/clients/evaluations/grade").mock(side_effect=slow)
        grader = _grader(on_result=results.append)
        watcher = _EndWatcher(grader)
        await run_test(Pipeline([grader, watcher]), frames_to_send=[_said("Hi"), *_reply("Hello.")])
    # the EndFrame was not held for the grade ...
    assert watcher.grade_ready_at_end is False
    # ... and teardown still waited for it, so nothing was dropped
    assert grader.result is not None and grader.result.passed is True
    assert results == [grader.result]


async def test_event_handler_fires():
    seen = []
    with respx.mock() as router:
        router.post(f"{BASE}/clients/evaluations/grade").mock(return_value=httpx.Response(200, json=GRADED))
        grader = _grader()

        @grader.event_handler("on_grade_result")
        async def on_grade(processor, result):
            seen.append(result.passed)

        await run_test(grader, frames_to_send=[_said("Hi"), SleepFrame(0.05)])
        await asyncio.sleep(0.05)
    assert seen == [True]


def test_to_turns_normalizes_roles_and_shapes():
    assert to_turns([("user", " hi "), {"role": "bot", "text": "hello"}, {"role": "tool_call", "content": "x"}, ("caller", "")]) == [
        {"role": "USER", "content": "hi"},
        {"role": "ASSISTANT", "content": "hello"},
        {"role": "TOOL_CALL", "content": "x"},
    ]


async def test_grade_transcript():
    with respx.mock() as router:
        route = router.post(f"{BASE}/clients/evaluations/grade").mock(return_value=httpx.Response(200, json=GRADED))
        result = await grade_transcript(
            [("user", "Where is order 1042?"), ("assistant", "It ships tomorrow.")],
            agent_instructions="You help customers track orders.",
            expected_outcome="The agent gives the order status.",
            evals=AsyncEvals("kid:sec", base_url=BASE),
        )
    assert result.passed is True
    body = json.loads(route.calls.last.request.content)
    assert body["turns"][1] == {"role": "ASSISTANT", "content": "It ships tomorrow."}
    assert route.calls.last.request.headers["Authorization"] == "kid:sec"
