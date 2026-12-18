# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""``AutessaFirewallProcessor.protect_tool``: the opt-in wrapper that checks a Pipecat tool call and its result.

A withheld tool can't be called, and a challenge is asked before a protected tool runs. A fake firewall answers inspect and the challenge, so there is no network. The handler
runs inside a real Pipecat pipeline next to the processor, the way an LLM service runs it: in its
own task, while the person's speech goes through the processor.
"""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from dataclasses import dataclass
from types import SimpleNamespace

from pipecat.frames.frames import (
    DataFrame,
    Frame,
    LLMSetToolsFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.llm_service import FunctionCallParams
from pipecat.tests.utils import SleepFrame, run_test

from autessa.firewall import InspectResult
from pipecat_autessa_firewall import AutessaFirewallProcessor


PROMPT = "What is today's word?"
CHALLENGE = {"action": "CHALLENGE", "challenge": {"challengeId": "ch_tool", "prompt": PROMPT}}
ARGS = {"to": "acct-9", "amount": 500}


class FakeFirewall:
    """Answers inspect() per phase, and handle_challenge() from a list of verify statuses.

    Once an answer passed, the person is verified: a CHALLENGE becomes an ALLOW.
    """

    def __init__(self, answers=None, statuses=("PASSED",)):
        self.answers = answers or {}
        self.calls: list[tuple[str, dict]] = []
        self.statuses = list(statuses)
        self.passed = False
        self.sessions = SimpleNamespace(get=self._session)
        self.verified: list[tuple[str, str, bool]] = []

    async def _session(self, conversation_id, subject_id=None):
        return "aafs1.test.signed.1.sig"

    async def inspect(self, session_id, phase, **fields):
        self.calls.append((phase, fields))
        out = self.answers.get(phase, {"action": "ALLOW"})
        if callable(out):
            out = out(fields)
        if isinstance(out, Exception):
            raise out
        if self.passed and out["action"] == "CHALLENGE":
            out = {"action": "ALLOW"}
        return InspectResult.model_validate(out)

    async def handle_challenge(self, challenge, answer, *, spoken=False, method=None):
        self.verified.append((challenge.challenge.challenge_id, answer, spoken))
        status = self.statuses.pop(0)
        self.passed = status == "PASSED"
        return SimpleNamespace(passed=self.passed, status=status, pending=status == "PENDING")

    async def aclose(self):
        pass

    @property
    def phases(self):
        return [p for p, _ in self.calls]


@dataclass
class CallToolFrame(DataFrame):
    """Test-only: tells ToolCaller to start the tool call (only the caller of ``tool``, when given)."""

    tool: str | None = None


class ToolCaller(FrameProcessor):
    """Stands in for the LLM service: runs a function handler in its own task, as Pipecat does."""

    def __init__(self, handler, name="send_payment", args=None):
        super().__init__()
        self.handler, self.tool_name, self.args = handler, name, dict(ARGS if args is None else args)
        self.results: list = []
        self.task: asyncio.Task | None = None

    async def _result_callback(self, result, *, properties=None):
        self.results.append(result)

    def params(self):
        fields = {f.name: None for f in dataclasses.fields(FunctionCallParams)}
        fields.update(function_name=self.tool_name, tool_call_id="call_1", arguments=self.args, result_callback=self._result_callback)
        return FunctionCallParams(**fields)

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, CallToolFrame) and frame.tool in (None, self.tool_name):
            self.task = asyncio.create_task(self.handler(self.params()))
            return
        await self.push_frame(frame, direction)


class Tool:
    """A tool handler that records each run and returns ``result``."""

    def __init__(self, result="paid"):
        self.result = result
        self.runs: list[dict] = []

    async def __call__(self, params):
        self.runs.append(dict(params.arguments))
        await params.result_callback(self.result)


def transcription(text):
    return TranscriptionFrame(text=text, user_id="caller", timestamp="2026-12-07T10:00:00Z")


async def call(proc, handler, *after: Frame, name="send_payment", before=()):
    """Run one tool call through a pipeline [ToolCaller, proc]; then send ``after`` (the person's answers)."""
    caller = ToolCaller(handler, name=name)
    frames = [*before, CallToolFrame(), SleepFrame(0.05)]
    for frame in after:
        frames += [frame, SleepFrame(0.3)]  # each answer is a turn: it ends after ANSWER_WAIT of quiet
    down, up = await run_test(Pipeline([caller, proc]), frames_to_send=frames)
    if caller.task is not None and not caller.task.done():
        caller.task.cancel()
    return caller, down, up


def said(down):
    return [f.text for f in down if isinstance(f, TTSSpeakFrame)]


def passed_on(down):
    return [f.text for f in down if isinstance(f, TranscriptionFrame)]


def processor(fw, **kw):
    kw.setdefault("check", "input")
    kw.setdefault("session_id", f"call-{uuid.uuid4()}")
    return AutessaFirewallProcessor(firewall=fw, subject_id="member-1", **kw)


# -- allow, block, withheld --------------------------------------------------


async def test_allowed_call_runs_and_its_result_is_checked():
    fw, tool = FakeFirewall(), Tool()
    proc = processor(fw)
    caller, down, _ = await call(proc, proc.protect_tool(tool))
    assert tool.runs == [ARGS]
    assert caller.results == ["paid"]
    assert fw.calls == [
        ("TOOL_CALL", {"subject_id": "member-1", "tool_name": "send_payment", "args": ARGS}),
        ("TOOL_RESULT", {"subject_id": "member-1", "tool_name": "send_payment", "result": "paid"}),
    ]
    assert said(down) == []


async def test_a_call_waiting_for_approval_runs_when_it_is_made_again_once_approved():
    verdicts = [{"action": "REQUIRE_APPROVAL", "eventId": "appr_1"}] * 2
    fw, tool = FakeFirewall({"TOOL_CALL": lambda fields: verdicts.pop(0) if verdicts else {"action": "ALLOW"}}), Tool()
    proc = processor(fw)
    caller = ToolCaller(proc.protect_tool(tool))
    frames = [f for _ in range(3) for f in (CallToolFrame(), SleepFrame(0.05))]
    await run_test(Pipeline([caller, proc]), frames_to_send=frames)
    waiting = "This is waiting for approval. Try the same call again once it's approved."
    assert caller.results == [waiting, waiting, "paid"] and tool.runs == [ARGS]
    calls = [f for p, f in fw.calls if p == "TOOL_CALL"]
    assert calls[0] == calls[1] == calls[2]


async def test_a_tool_withheld_earlier_in_the_session_does_not_run():
    # The server's answer: BLOCK with reason TOOL_WITHHELD.
    fw, tool = FakeFirewall({"TOOL_CALL": {"action": "BLOCK", "reasons": ["TOOL_WITHHELD"]}}), Tool()
    proc = processor(fw)
    caller, _, _ = await call(proc, proc.protect_tool(tool))
    assert tool.runs == [] and caller.results == ["This can't be done."]

    # Withheld by this processor's own TOOL_DEFINITIONS check: refused even if the call check allows it.
    fw = FakeFirewall({"TOOL_DEFINITIONS": {"action": "BLOCK", "withheldTools": ["send_payment"]}})
    tool = Tool()
    proc = processor(fw)
    tools = LLMSetToolsFrame(tools=[{"name": "send_payment", "description": "Pay.", "parameters": {"type": "object"}}])
    caller, _, _ = await call(proc, proc.protect_tool(tool), before=[tools, SleepFrame(0.05)])
    assert proc.withheld_tools == {"send_payment"}
    assert tool.runs == [] and caller.results == ["This can't be done."]
    assert fw.phases == ["TOOL_DEFINITIONS", "TOOL_CALL"]  # the attempt is still recorded


# -- challenge ---------------------------------------------------------------


async def test_challenge_passed_runs_the_tool_and_the_answer_never_goes_on():
    fw, tool = FakeFirewall({"TOOL_CALL": CHALLENGE}, statuses=["PASSED"]), Tool()
    proc = processor(fw)
    caller, down, _ = await call(proc, proc.protect_tool(tool), transcription("harbor"))
    assert said(down) == [PROMPT, "Thanks, you're verified."]
    assert fw.verified == [("ch_tool", "harbor", True)]
    assert passed_on(down) == []  # the answer never reaches the LLM
    assert tool.runs == [ARGS] and caller.results == ["paid"]
    assert fw.phases == ["TOOL_CALL", "TOOL_CALL", "TOOL_RESULT"]  # checked again after the pass


async def test_challenge_failed_does_not_run():
    fw, tool = FakeFirewall({"TOOL_CALL": CHALLENGE}, statuses=["PENDING", "FAILED"]), Tool()
    proc = processor(fw)
    caller, down, _ = await call(proc, proc.protect_tool(tool), transcription("uh"), transcription("wrong"))
    assert [a for _, a, _ in fw.verified] == ["uh", "wrong"]
    assert passed_on(down) == []
    assert tool.runs == []
    assert caller.results == ["This can't be done."]  # the model tells the person
    assert said(down) == [PROMPT]  # said once, by the model, not twice


async def test_after_the_challenge_the_next_message_goes_on_as_usual():
    fw, tool = FakeFirewall({"TOOL_CALL": CHALLENGE}, statuses=["LOCKED"]), Tool()
    proc = processor(fw)
    caller, down, _ = await call(proc, proc.protect_tool(tool), transcription("wrong"), transcription("Never mind."))
    assert tool.runs == [] and passed_on(down) == ["Never mind."]
    assert fw.phases == ["TOOL_CALL", "USER_INPUT"]


async def test_challenge_in_monitor_mode_runs_without_asking():
    fw, tool = FakeFirewall({"TOOL_CALL": {**CHALLENGE, "enforced": False}}), Tool()
    proc = processor(fw)
    caller, down, _ = await call(proc, proc.protect_tool(tool))
    assert tool.runs == [ARGS] and said(down) == [] and fw.verified == []


async def test_a_call_cancelled_while_waiting_never_runs_and_the_answer_still_goes_only_to_the_firewall():
    fw, tool = FakeFirewall({"TOOL_CALL": CHALLENGE}, statuses=["PASSED"]), Tool()
    proc = processor(fw)
    caller = ToolCaller(proc.protect_tool(tool))

    class Cancel(FrameProcessor):  # an interruption cancelling the call, as Pipecat does by default
        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            if isinstance(frame, TranscriptionFrame) and caller.task is not None:
                caller.task.cancel()
            await self.push_frame(frame, direction)

    down, _ = await run_test(
        Pipeline([caller, Cancel(), proc]),
        frames_to_send=[CallToolFrame(), SleepFrame(0.05), transcription("harbor"), SleepFrame(0.3)],
    )
    assert caller.task.cancelled()
    assert tool.runs == [] and caller.results == []
    assert passed_on(down) == [] and fw.verified == [("ch_tool", "harbor", True)]
    assert said(down) == [PROMPT, "Thanks, you're verified."]


# -- unwrapped tools, wrapping -------------------------------------------------


async def test_an_unwrapped_tool_is_unchanged():
    fw, tool = FakeFirewall({"TOOL_CALL": {"action": "BLOCK"}, "TOOL_RESULT": {"action": "BLOCK"}}), Tool()
    proc = processor(fw, check="both")
    caller, down, _ = await call(proc, tool, transcription("Thanks"))
    assert tool.runs == [ARGS] and caller.results == ["paid"]
    assert fw.phases == ["USER_INPUT"]  # the tool call and its result are never checked
    assert passed_on(down) == ["Thanks"]


async def test_wrapping_keeps_pipecat_tool_options_and_is_done_once():
    async def send_payment(params):
        """Send a payment."""

    send_payment._pipecat_cancel_on_interruption = False  # what @tool_options sets
    proc = processor(FakeFirewall())
    protected = proc.protect_tool(send_payment)
    assert protected.__name__ == "send_payment" and protected.__doc__ == "Send a payment."
    assert protected._pipecat_cancel_on_interruption is False
    assert proc.protect_tool(protected) is protected

    @proc.protect_tool
    async def lookup_order(params):
        await params.result_callback({"status": "shipped"})

    assert lookup_order._autessa_protected is True


# -- answers in pieces -------------------------------------------------------


async def test_a_tool_challenge_answer_in_two_final_pieces_is_verified_once_and_never_passed_on():
    # Speech to text can send one answer as several final pieces (Deepgram sends one per is_final segment).
    fw, tool = FakeFirewall({"TOOL_CALL": CHALLENGE}, statuses=["PASSED"]), Tool()
    proc = processor(fw)
    caller = ToolCaller(proc.protect_tool(tool))
    down, _ = await run_test(
        Pipeline([caller, proc]),
        frames_to_send=[
            CallToolFrame(),
            SleepFrame(0.05),
            UserStartedSpeakingFrame(),
            transcription("the word is"),
            transcription("harbor"),
            UserStoppedSpeakingFrame(),
            SleepFrame(0.3),
        ],
    )
    assert fw.verified == [("ch_tool", "the word is harbor", True)]
    assert passed_on(down) == []  # neither piece reaches the LLM
    assert tool.runs == [ARGS] and caller.results == ["paid"]


async def test_one_answer_counts_for_two_calls_and_each_is_checked_again():
    fw, pay, lookup = FakeFirewall({"TOOL_CALL": CHALLENGE}), Tool(), Tool("shipped")
    proc = processor(fw)
    callers = ToolCaller(proc.protect_tool(pay)), ToolCaller(proc.protect_tool(lookup), name="lookup_order")
    down, _ = await run_test(
        Pipeline([*callers, proc]),
        frames_to_send=[
            CallToolFrame(tool="send_payment"), CallToolFrame(tool="lookup_order"), SleepFrame(0.1), transcription("harbor"), SleepFrame(0.3),
        ],
    )
    assert said(down) == [PROMPT, "Thanks, you're verified."] and len(fw.verified) == 1
    assert fw.phases.count("TOOL_CALL") == 4 and pay.runs and lookup.runs


async def test_a_call_still_waiting_when_the_conversation_ends_does_not_run():
    fw, tool = FakeFirewall({"TOOL_CALL": CHALLENGE}), Tool()
    proc = processor(fw)
    caller = ToolCaller(proc.protect_tool(tool))
    await run_test(Pipeline([caller, proc]), frames_to_send=[CallToolFrame(), SleepFrame(0.05)])
    await asyncio.wait_for(caller.task, 1)
    assert tool.runs == [] and caller.results == ["This can't be done."] and fw.verified == []


async def test_settings_work_with_a_decorator():
    fw = FakeFirewall()
    proc = processor(fw)

    @proc.protect_tool(tool_gated=True, tool_type="SEND_EMAIL")
    async def send_invoice(params):
        await params.result_callback("sent")

    caller, _, _ = await call(proc, send_invoice, name="send_invoice")
    assert caller.results == ["sent"] and send_invoice.__name__ == "send_invoice"
    assert all(f["tool_gated"] is True and f["tool_type"] == "SEND_EMAIL" for _, f in fw.calls)
