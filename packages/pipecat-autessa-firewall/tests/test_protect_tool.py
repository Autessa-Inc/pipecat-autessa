# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""``AutessaFirewallProcessor.protect_tool``: the opt-in wrapper that checks a Pipecat tool call and its result.

Duress stops the tool, a withheld tool can't be called, and a challenge is asked before a protected
tool runs. A fake firewall answers inspect and the challenge, so there is no network. The handler
runs inside a real Pipecat pipeline next to the processor, the way an LLM service runs it: in its
own task, while the person's speech goes through the processor.
"""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from pipecat.frames.frames import (
    DataFrame,
    ErrorFrame,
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

from autessa.core import AuthError, ServerError
from autessa.core.models import FirewallChallengeVerifyResponse
from autessa.firewall import InspectResult
from pipecat_autessa_firewall import NOT_AVAILABLE, TOOL_RESULT_WITHHELD, AutessaFirewallProcessor
from pipecat_autessa_firewall import processor as processor_module


@pytest.fixture(autouse=True)
def quick_answer_wait(monkeypatch):
    # The caller's turn ends after ANSWER_WAIT seconds of quiet while a challenge waits; keep tests quick.
    monkeypatch.setattr(processor_module, "ANSWER_WAIT", 0.1)

PROMPT = "What is today's word?"
CHALLENGE = {"action": "CHALLENGE", "challenge": {"challengeId": "ch_tool", "prompt": PROMPT}}
ARGS = {"to": "acct-9", "amount": 500}


class FakeFirewall:
    """Answers inspect() per phase, and handle_challenge() from a list of verify statuses."""

    def __init__(self, answers=None, statuses=("PASSED",), duress=False):
        self.answers = answers or {}
        self.calls: list[tuple[str, dict]] = []
        self.statuses = list(statuses)
        self.duress = duress
        self.verified: list[tuple[str, str, bool]] = []

    async def inspect(self, session_id, phase, **fields):
        self.calls.append((phase, fields))
        out = self.answers.get(phase, {"action": "ALLOW"})
        if callable(out):
            out = out(fields)
        if isinstance(out, Exception):
            raise out
        return InspectResult.model_validate(out)

    async def handle_challenge(self, challenge, answer, *, spoken=False, method=None):
        # Shaped like the core's ChallengeResult (which never holds the answer).
        self.verified.append((challenge.challenge.challenge_id, answer, spoken))
        status = self.statuses.pop(0)
        return SimpleNamespace(
            passed=status == "PASSED", status=status, locked=status == "LOCKED", pending=status == "PENDING",
            attempts_left=None, duress=self.duress and status == "PASSED", challenge_id=challenge.challenge.challenge_id,
        )

    @property
    def challenge(self):
        # The message path's verify call (firewall.challenge.verify), answered from the same statuses.
        async def verify(challenge_id, answer=None, **kw):
            self.verified.append((challenge_id, answer, "transcript" in kw))
            status = self.statuses.pop(0)
            return FirewallChallengeVerifyResponse(status=status, duress=self.duress and status == "PASSED")

        return SimpleNamespace(verify=verify)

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
    kw.setdefault("session_id", f"call-{uuid.uuid4()}")  # duress is remembered per session, process-wide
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


async def test_blocked_call_does_not_run_and_the_model_gets_the_safe_text():
    for answer, expected in (
        ({"action": "BLOCK", "reasons": ["EXFILTRATION"]}, "The Autessa firewall stopped this tool call."),
        ({"action": "BLOCK", "safeReply": "I can't send payments."}, "I can't send payments."),
    ):
        fw, tool = FakeFirewall({"TOOL_CALL": answer}), Tool()
        proc = processor(fw)
        caller, _, _ = await call(proc, proc.protect_tool(tool))
        assert tool.runs == []
        assert caller.results == [expected]
        assert fw.phases == ["TOOL_CALL"]


async def test_approval_needed_does_not_run():
    fw, tool = FakeFirewall({"TOOL_CALL": {"action": "REQUIRE_APPROVAL", "eventId": "appr_1"}}), Tool()
    proc = processor(fw, approval_message="A person needs to approve this first.")
    caller, _, _ = await call(proc, proc.protect_tool(tool))
    assert tool.runs == [] and caller.results == ["A person needs to approve this first."]


async def test_a_tool_withheld_earlier_in_the_session_does_not_run():
    # The server's answer: BLOCK with reason TOOL_WITHHELD.
    fw, tool = FakeFirewall({"TOOL_CALL": {"action": "BLOCK", "reasons": ["TOOL_WITHHELD"]}}), Tool()
    proc = processor(fw)
    caller, _, _ = await call(proc, proc.protect_tool(tool))
    assert tool.runs == [] and caller.results == ["The Autessa firewall stopped this tool call."]

    # Withheld by this processor's own TOOL_DEFINITIONS check: refused even if the call check allows it.
    fw = FakeFirewall({"TOOL_DEFINITIONS": {"action": "BLOCK", "withheldTools": ["send_payment"]}})
    tool = Tool()
    proc = processor(fw)
    tools = LLMSetToolsFrame(tools=[{"name": "send_payment", "description": "Pay.", "parameters": {"type": "object"}}])
    caller, _, _ = await call(proc, proc.protect_tool(tool), before=[tools, SleepFrame(0.05)])
    assert proc.withheld_tools == {"send_payment"}
    assert tool.runs == [] and caller.results == ["The Autessa firewall stopped this tool call."]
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
    assert fw.phases == ["TOOL_CALL", "TOOL_RESULT"]  # the answer is verified, not inspected


async def test_challenge_failed_does_not_run():
    fw, tool = FakeFirewall({"TOOL_CALL": CHALLENGE}, statuses=["PENDING", "FAILED"]), Tool()
    proc = processor(fw)
    caller, down, _ = await call(proc, proc.protect_tool(tool), transcription("uh"), transcription("wrong"))
    assert [a for _, a, _ in fw.verified] == ["uh", "wrong"]
    assert passed_on(down) == []
    assert tool.runs == []
    assert caller.results == ["Sorry, I couldn't verify you."]  # the model tells the person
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


async def test_challenge_on_an_output_only_processor_fails_closed():
    fw, tool = FakeFirewall({"TOOL_CALL": CHALLENGE}), Tool()
    proc = processor(fw, check="output")
    caller, down, up = await call(proc, proc.protect_tool(tool))
    assert tool.runs == [] and caller.results == ["Sorry, I couldn't verify you."]
    assert any(isinstance(f, ErrorFrame) and "check='input'" in f.error for f in up)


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


# -- duress ------------------------------------------------------------------


async def test_duress_answer_sounds_verified_but_the_tool_does_not_run():
    fw, tool = FakeFirewall({"TOOL_CALL": CHALLENGE}, statuses=["PASSED"], duress=True), Tool()
    proc = processor(fw)
    seen = []

    @proc.event_handler("on_duress")
    async def on_duress(processor, result):
        seen.append(result.duress)

    caller, down, _ = await call(proc, proc.protect_tool(tool), transcription("sunflower"))
    assert said(down) == [PROMPT, "Thanks, you're verified."]  # the same as a pass
    assert tool.runs == []
    assert caller.results == ["That isn't available right now."] == [NOT_AVAILABLE]
    assert seen == [True]
    assert passed_on(down) == [] and fw.phases == ["TOOL_CALL"]


async def test_duress_at_the_tool_call_does_not_run():
    fw, tool = FakeFirewall({"TOOL_CALL": {"action": "DURESS"}}), Tool()
    proc = processor(fw)
    seen = []

    @proc.event_handler("on_duress")
    async def on_duress(processor, result):
        seen.append(result.action)

    caller, down, _ = await call(proc, proc.protect_tool(tool))
    assert tool.runs == [] and caller.results == [NOT_AVAILABLE] and seen == ["DURESS"]
    assert said(down) == []

    # Monitor mode stops nothing.
    fw, tool = FakeFirewall({"TOOL_CALL": {"action": "DURESS", "enforced": False}}), Tool()
    proc = processor(fw)
    caller, _, _ = await call(proc, proc.protect_tool(tool))
    assert tool.runs == [ARGS] and caller.results == ["paid"]


# -- results, failures, unwrapped tools --------------------------------------


async def test_a_stopped_result_is_withheld():
    fw, tool = FakeFirewall({"TOOL_RESULT": {"action": "BLOCK", "reasons": ["SECRET_LEAK"]}}), Tool("card 4111111111111111")
    proc = processor(fw)
    caller, _, _ = await call(proc, proc.protect_tool(tool))
    assert tool.runs == [ARGS]
    assert caller.results == [TOOL_RESULT_WITHHELD]
    assert fw.phases == ["TOOL_CALL", "TOOL_RESULT"]


async def test_fail_closed_on_an_inspect_error():
    fw, tool = FakeFirewall({"TOOL_CALL": ServerError("down", status=503, code="SERVER_ERROR")}), Tool()
    proc = processor(fw)
    caller, _, up = await call(proc, proc.protect_tool(tool))
    assert tool.runs == [] and caller.results == ["The Autessa firewall stopped this tool call."]
    assert any(isinstance(f, ErrorFrame) and "TOOL_CALL" in f.error for f in up)

    # A result that can't be checked is withheld too.
    fw, tool = FakeFirewall({"TOOL_RESULT": ServerError("down", status=503, code="SERVER_ERROR")}), Tool()
    proc = processor(fw)
    caller, _, _ = await call(proc, proc.protect_tool(tool))
    assert tool.runs == [ARGS] and caller.results == [TOOL_RESULT_WITHHELD]

    # fail_open=True lets both through.
    fw, tool = FakeFirewall({"TOOL_CALL": ServerError("down", status=503, code="SERVER_ERROR"), "TOOL_RESULT": ServerError("down", status=503, code="SERVER_ERROR")}), Tool()
    proc = processor(fw, fail_open=True)
    caller, _, _ = await call(proc, proc.protect_tool(tool))
    assert tool.runs == [ARGS] and caller.results == ["paid"]


async def test_a_key_error_stops_the_tool_even_with_fail_open():
    err = AuthError("The API key is not valid.", status=401, code="UNAUTHORIZED")
    fw, tool = FakeFirewall({"TOOL_CALL": err}), Tool()
    proc = processor(fw, fail_open=True)
    caller, _, up = await call(proc, proc.protect_tool(tool))
    assert tool.runs == [] and caller.results == ["The Autessa firewall stopped this tool call."]
    assert any(isinstance(f, ErrorFrame) and "not valid" in f.error and "fail_open doesn't apply" in f.error for f in up)

    # A result that can't be checked for the same reason is withheld.
    fw, tool = FakeFirewall({"TOOL_RESULT": err}), Tool()
    proc = processor(fw, fail_open=True)
    caller, _, _ = await call(proc, proc.protect_tool(tool))
    assert tool.runs == [ARGS] and caller.results == [TOOL_RESULT_WITHHELD]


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


# -- duress is remembered for the session (as in an Autessa agent) -----------


async def test_duress_answer_to_a_message_challenge_sounds_verified_but_the_message_never_goes_on():
    fw = FakeFirewall({"USER_INPUT": CHALLENGE}, statuses=["PASSED"], duress=True)
    proc = processor(fw)
    seen = []

    @proc.event_handler("on_duress")
    async def on_duress(processor, result):
        seen.append(result.duress)

    down, _ = await run_test(
        proc, frames_to_send=[transcription("Move $500 to my new account."), SleepFrame(0.3), transcription("sunflower"), SleepFrame(0.3)]
    )
    assert said(down) == [PROMPT, "Thanks, you're verified.", "That isn't available right now."]
    assert passed_on(down) == []  # neither the request nor the answer reaches the LLM
    assert seen == [True]


async def test_after_duress_a_later_challenge_is_not_asked_and_other_messages_go_on():
    sid = f"call-{uuid.uuid4()}"

    def answer(fields):
        return CHALLENGE if "transfer" in (fields.get("text") or "") else {"action": "ALLOW"}

    fw = FakeFirewall({"USER_INPUT": answer}, statuses=["PASSED"], duress=True)
    proc = processor(fw, session_id=sid)
    down, _ = await run_test(
        proc,
        frames_to_send=[
            transcription("Make a transfer."),
            SleepFrame(0.3),
            transcription("sunflower"),
            SleepFrame(0.3),
            transcription("Make another transfer."),
            transcription("What are your hours?"),
        ],
    )
    assert said(down) == [PROMPT, "Thanks, you're verified.", NOT_AVAILABLE, NOT_AVAILABLE]
    assert len(fw.verified) == 1  # the second challenge was never asked
    assert passed_on(down) == ["What are your hours?"]


async def test_duress_at_a_message_challenge_also_refuses_challenged_tool_calls_in_that_session():
    def tool_call(fields):
        return CHALLENGE if fields["tool_name"] == "send_payment" else {"action": "ALLOW"}

    fw = FakeFirewall({"USER_INPUT": CHALLENGE, "TOOL_CALL": tool_call}, statuses=["PASSED"], duress=True)
    proc = processor(fw)
    pay, lookup = Tool(), Tool()
    pay_caller, lookup_caller = ToolCaller(proc.protect_tool(pay)), ToolCaller(proc.protect_tool(lookup), name="lookup_order")
    down, _ = await run_test(
        Pipeline([pay_caller, lookup_caller, proc]),
        frames_to_send=[
            transcription("Pay my bill."),
            SleepFrame(0.3),
            transcription("sunflower"),
            SleepFrame(0.3),
            CallToolFrame(tool="send_payment"),
            SleepFrame(0.1),
            CallToolFrame(tool="lookup_order"),
            SleepFrame(0.1),
        ],
    )
    assert pay.runs == [] and pay_caller.results == [NOT_AVAILABLE]
    assert said(down) == [PROMPT, "Thanks, you're verified.", NOT_AVAILABLE] and len(fw.verified) == 1  # not asked again
    # A tool the firewall allows still runs: only guarded steps are refused.
    assert lookup.runs == [ARGS]


async def test_a_tool_a_duress_challenge_guarded_never_runs_again_in_that_session():
    # The first call is challenged; later the firewall allows it, but the tool the duress challenge guarded
    # still doesn't run.
    verdicts = [CHALLENGE]
    fw = FakeFirewall({"TOOL_CALL": lambda fields: verdicts.pop(0) if verdicts else {"action": "ALLOW"}}, statuses=["PASSED"], duress=True)
    tool = Tool()
    proc = processor(fw)
    caller = ToolCaller(proc.protect_tool(tool))
    await run_test(
        Pipeline([caller, proc]),
        frames_to_send=[CallToolFrame(), SleepFrame(0.05), transcription("sunflower"), SleepFrame(0.3), CallToolFrame(), SleepFrame(0.1)],
    )
    assert tool.runs == [] and caller.results == [NOT_AVAILABLE, NOT_AVAILABLE]
    assert fw.phases == ["TOOL_CALL", "TOOL_CALL"]  # the attempt is still recorded

    # Another session is not affected.
    proc = processor(FakeFirewall())
    caller, _, _ = await call(proc, proc.protect_tool(tool))
    assert tool.runs == [ARGS]


def test_duress_memory_is_bounded_and_drops_the_oldest_session():
    from pipecat_autessa_firewall.processor import _DuressSessions

    sessions = _DuressSessions(limit=2)
    sessions.mark("a", "send_payment")
    sessions.mark("b")
    sessions.mark("a")  # seen again: now the newest
    sessions.mark("c")
    assert "b" not in sessions and "a" in sessions and "c" in sessions
    assert sessions.guarded("a", "send_payment") and not sessions.guarded("c", "send_payment")



# -- answers in pieces, duress at a result, end of a conversation ------------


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


async def test_duress_at_the_tool_result_withholds_it():
    # The server answers DURESS at TOOL_RESULT when a result would disclose records in a duress conversation.
    fw, tool = FakeFirewall({"TOOL_RESULT": {"action": "DURESS"}}), Tool("card 4111111111111111")
    proc = processor(fw)
    seen = []

    @proc.event_handler("on_duress")
    async def on_duress(processor, result):
        seen.append(result.action)

    caller, _, _ = await call(proc, proc.protect_tool(tool))
    assert tool.runs == [ARGS] and caller.results == [NOT_AVAILABLE] and seen == ["DURESS"]

    fw, tool = FakeFirewall({"TOOL_RESULT": {"action": "DURESS", "enforced": False}}), Tool("card 4111111111111111")
    proc = processor(fw)
    caller, _, _ = await call(proc, proc.protect_tool(tool))
    assert caller.results == ["card 4111111111111111"]  # monitor mode withholds nothing


async def test_duress_is_forgotten_when_the_conversation_ends():
    # A process-wide memory keyed by session_id would carry one call's duress into the next call that
    # reuses the id (as the old quickstart's fixed session_id="call-1" did).
    sid = f"call-{uuid.uuid4()}"
    fw, tool = FakeFirewall({"TOOL_CALL": CHALLENGE}, statuses=["PASSED"], duress=True), Tool()
    proc = processor(fw, session_id=sid)
    caller, _, _ = await call(proc, proc.protect_tool(tool), transcription("sunflower"))
    assert tool.runs == [] and caller.results == [NOT_AVAILABLE]

    proc = processor(FakeFirewall(), session_id=sid)  # the next call, same id
    caller, _, _ = await call(proc, proc.protect_tool(tool))
    assert tool.runs == [ARGS] and caller.results == ["paid"]
