# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""``AutessaFirewallProcessor.protect_tool``: the opt-in wrapper that checks a Pipecat tool call and its result.

The handler runs inside a real Pipecat pipeline next to the processor, the way an LLM service runs it: in its
own task. How a call waits for the caller is in ``test_verifying.py``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from dataclasses import dataclass

from pipecat.frames.frames import (
    DataFrame,
    Frame,
    TranscriptionFrame,
    TTSSpeakFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.llm_service import FunctionCallParams
from pipecat.tests.utils import SleepFrame, run_test

from autessa.firewall import AsyncFirewall
from autessa.firewall._result import verdict_of
from pipecat_autessa_firewall import AutessaFirewallProcessor


ARGS = {"to": "acct-9", "amount": 500}


class FakeFirewall(AsyncFirewall):
    """The SDK's client, with an answer for each phase in place of the server."""

    def __init__(self, answers=None):
        super().__init__("k:s", firewall_id="fw_test")
        self.answers = answers or {}
        self.calls: list[tuple[str, dict]] = []
        self.sessions.get = self._session

    async def _session(self, conversation_id, subject_id=None):
        return "aafs1.test.signed.1.sig"

    async def inspect(self, session_id, phase, **fields):
        self.calls.append((phase, fields))
        return verdict_of(self.answers.get(phase, {"action": "ALLOW"}), phase)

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
    about = {"subject_id": "member-1", "voice": True, "firewall_id": "fw_test"}
    assert fw.calls == [
        ("TOOL_CALL", {**about, "tool_name": "send_payment", "args": ARGS}),
        ("TOOL_RESULT", {**about, "tool_name": "send_payment", "result": fw.calls[1][1]["result"], "args": ARGS}),
    ]
    assert said(down) == []


# -- challenge ---------------------------------------------------------------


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


async def test_settings_work_with_a_decorator():
    fw = FakeFirewall()
    proc = processor(fw)

    @proc.protect_tool(tool_gated=True, tool_type="SEND_EMAIL")
    async def send_invoice(params):
        await params.result_callback("sent")

    caller, _, _ = await call(proc, send_invoice, name="send_invoice")
    assert caller.results == ["sent"] and send_invoice.__name__ == "send_invoice"
    assert all(f["tool_gated"] is True and f["tool_type"] == "SEND_EMAIL" for _, f in fw.calls)


async def test_a_blocked_call_and_a_blocked_result():
    for phase, runs, shown in (("TOOL_CALL", [], "This can't be done."), ("TOOL_RESULT", [ARGS], "Result removed by policy.")):
        tool = Tool()
        proc = processor(FakeFirewall({phase: {"action": "BLOCK", "reasons": ["TOOL_WITHHELD"]}}))
        caller, down, _ = await call(proc, proc.protect_tool(tool))
        assert tool.runs == runs and caller.results == [shown] and said(down) == []


async def test_an_output_processor_cannot_ask_so_the_model_is_told():
    fw, tool = FakeFirewall({"TOOL_CALL": {"action": "VERIFY_FIRST", "challenge": {"challengeId": "ch_1"}}}), Tool()
    proc = processor(fw, check="output")
    caller, down, _ = await call(proc, proc.protect_tool(tool))
    assert tool.runs == [] and said(down) == [] and caller.results[0].startswith("This needs the person to verify")
