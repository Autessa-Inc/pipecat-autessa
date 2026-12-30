# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""``play``: one step of a conversation. ``Bot``: whole conversations with Pipecat's own context and tool calls.

Both use the real processor, the real client and a stand-in server.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx
from pipecat.audio.dtmf.types import KeypadEntry
from pipecat.frames.frames import (
    ErrorFrame,
    InputAudioRawFrame,
    InputDTMFFrame,
    InterruptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMSetToolsFrame,
    LLMTextFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.services.llm_service import FunctionCallFromLLM, FunctionCallParams, LLMService
from pipecat.tests.utils import SleepFrame, run_test

from autessa.firewall import AsyncFirewall
from autessa.firewall.testing import SCENARIO_FIREWALL_ID, ScenarioServer
from pipecat_autessa_firewall import AutessaFirewallProcessor

TOOL_SETTINGS = {"toolType": "tool_type", "toolGated": "tool_gated", "toolDisclosure": "tool_disclosure"}
CONVERSATION = "phone-call-0001"


def client(server: ScenarioServer, **options: Any) -> AsyncFirewall:
    http = httpx.AsyncClient(transport=server.transport)
    return AsyncFirewall("k:s", firewall_id=SCENARIO_FIREWALL_ID, max_attempts=1, http_client=http, **options)


def says_words(text: str) -> TranscriptionFrame:
    return TranscriptionFrame(text=text, user_id="caller", timestamp="2026-12-16T10:00:00Z")


@dataclass
class Seen:
    """What came out of one step."""

    passed_on: list[str] = field(default_factory=list)  # messages the LLM gets
    said: list[str] = field(default_factory=list)  # what the bot says of its own
    reply: str | None = None  # the bot's reply, after its check
    ran: bool = False  # the tool ran
    ran_with: Any = None
    tool_result: Any = None  # what the model gets as the tool's result
    tools: list[str] | None = None  # the tools the LLM is offered
    errors: list[str] = field(default_factory=list)
    stopped: list[str] = field(default_factory=list)  # phases on_blocked fired for


class _RunTool(FrameProcessor):
    """Runs a handler in its own task at the first frame that says so, as an LLM service would."""

    def __init__(self, handler, name, args):
        super().__init__()
        self.handler, self.tool_name, self.args, self.results = handler, name, args, []
        self.task: asyncio.Task | None = None

    async def _result(self, result, *, properties=None):
        self.results.append(result)

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame) and frame.text == "run the tool":
            fields = {f.name: None for f in dataclasses.fields(FunctionCallParams)}
            fields.update(
                function_name=self.tool_name, tool_call_id="call_1", arguments=self.args, result_callback=self._result
            )
            self.task = asyncio.create_task(self.handler(FunctionCallParams(**fields)))
            return
        await self.push_frame(frame, direction)


async def play(
    server: ScenarioServer, send: dict[str, Any], *, session_id="call-000001", subject_id="member-1", **options: Any
) -> Seen:
    """Send one step (an inspect request's fields). Nobody can be asked to verify."""
    phase, seen = send["phase"], Seen()
    listed = send.get("tools") or [{"name": send.get("toolName"), "server": send.get("toolServer")}]
    options.setdefault("tool_server", {t["name"]: t["server"] for t in listed if t.get("server")})
    options.setdefault("check", "both")
    fw = client(server)
    proc = AutessaFirewallProcessor(
        firewall=fw, session_id=session_id, subject_id=subject_id, voice=phase == "VOICE",
        ask=lambda question: None, **options,
    )

    @proc.event_handler("on_blocked")
    async def on_blocked(processor, blocked_phase, result):
        seen.stopped.append(blocked_phase)

    pipeline: FrameProcessor = proc
    runner = None
    if phase == "USER_INPUT":
        frames = [says_words(send["text"])]
    elif phase == "FINAL_RESPONSE":
        frames = [LLMFullResponseStartFrame(), LLMTextFrame(send["text"]), LLMFullResponseEndFrame()]
    elif phase == "TOOL_DEFINITIONS":
        frames = [LLMSetToolsFrame(tools=list(send["tools"]))]
    elif phase == "VOICE":
        audio = InputAudioRawFrame(audio=b"\x01\x00" * 8, sample_rate=16000, num_channels=1)
        frames = [UserStartedSpeakingFrame(), audio, UserStoppedSpeakingFrame(), SleepFrame(0.1)]
    else:

        async def tool(params):
            seen.ran, seen.ran_with = True, json.loads(json.dumps(params.arguments))
            await params.result_callback(send.get("result", "done"))

        settings = {name: send[k] for k, name in TOOL_SETTINGS.items() if k in send}
        runner = _RunTool(proc.protect_tool(tool, **settings), send["toolName"], send.get("args") or {})
        pipeline = Pipeline([runner, proc])
        frames = [says_words("run the tool"), SleepFrame(0.1)]
    try:
        down, up = await run_test(pipeline, frames_to_send=frames)
    finally:
        await fw.aclose()
    if runner is not None:
        assert runner.task is not None
        await asyncio.wait_for(runner.task, 1)
        (seen.tool_result,) = runner.results
    seen.passed_on = [f.text for f in down if isinstance(f, TranscriptionFrame)]
    seen.said = [f.text for f in down if isinstance(f, TTSSpeakFrame)]
    seen.errors = [f.error for f in up if isinstance(f, ErrorFrame)]
    if phase == "FINAL_RESPONSE":
        seen.reply = "".join(f.text for f in down if isinstance(f, LLMTextFrame))
    for f in down:
        if isinstance(f, LLMSetToolsFrame):
            seen.tools = [t["name"] for t in f.tools]
    return seen


class FakeLLM(LLMService):
    """Does each of ``steps`` in turn, a reply or the calls ``(tool, arguments)``, then says "done".

    The calls go through Pipecat's own function-call code.
    """

    def __init__(self, steps: Sequence[Any]) -> None:
        super().__init__()
        self.steps = list(steps)
        self.seen: list[str] = []
        self.offered: list[list[str]] = []

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if not isinstance(frame, LLMContextFrame):
            await self.push_frame(frame, direction)
            return
        self.seen.append(json.dumps(frame.context.messages, default=str))
        self.offered.append([t.name for t in getattr(frame.context.tools, "standard_tools", None) or []])
        step = self.steps.pop(0) if self.steps else "done"
        await self.push_frame(LLMFullResponseStartFrame())
        if isinstance(step, str):
            await self.push_frame(LLMTextFrame(step))
        else:
            await self.run_function_calls(
                [
                    FunctionCallFromLLM(
                        function_name=name, tool_call_id=f"call_{len(self.seen)}_{n}", arguments=json.loads(json.dumps(args)),
                        context=frame.context,
                    )
                    for n, (name, args) in enumerate(step)
                ]
            )
        await self.push_frame(LLMFullResponseEndFrame())


class _Tap(FrameProcessor):
    """Keeps every frame that passes, and what the bot says."""

    def __init__(self, frames: list[Any]) -> None:
        super().__init__()
        self.frames = frames

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        self.frames.append(frame)
        await self.push_frame(frame, direction)


class Bot:
    """``answers`` are for the checks of tool calls and results; every other check is an ALLOW."""

    def __init__(
        self,
        steps: Sequence[Any],
        handlers: dict[str, Any],
        *answers: Any,
        verify: Sequence[Any] = (),
        phases: Sequence[str] = ("TOOL_CALL", "TOOL_RESULT"),
        cancel_on_interruption: bool = False,
        context: LLMContext | None = None,
        before: Sequence[FrameProcessor] = (),
        **options: Any,
    ) -> None:
        self.server = ScenarioServer(answers, match=lambda _, body: body["phase"] in phases, verify=verify)
        self.firewall = client(self.server)
        self.context = context or LLMContext()
        self.frames: list[Any] = []
        self.runs: list[tuple[str, Any]] = []
        self.blocked: list[str] = []
        self.llm = FakeLLM(steps)
        options = {"session_id": CONVERSATION, "subject_id": "ana", **options}
        self.proc = AutessaFirewallProcessor(firewall=self.firewall, check="input", **options)
        output = AutessaFirewallProcessor(firewall=self.firewall, check="output", session_id=CONVERSATION, subject_id="ana")
        for name, handler in handlers.items():
            self.llm.register_function(
                name, self.proc.protect_tool(handler), cancel_on_interruption=cancel_on_interruption
            )

        @self.proc.event_handler("on_tool_run")
        async def on_tool_run(processor, name, run):
            self.runs.append((name, run))

        @self.proc.event_handler("on_blocked")
        async def on_blocked(processor, phase, result):
            self.blocked.append(phase)

        pair = LLMContextAggregatorPair(self.context)
        self.pipeline = Pipeline(
            [*before, _Tap(self.frames), self.proc, _Tap(self.frames), pair.user(), self.llm, output,
             _Tap(self.frames), pair.assistant()]
        )

    async def play(self, *frames: Any) -> None:
        with contextlib.suppress(asyncio.CancelledError):
            await run_test(self.pipeline, frames_to_send=[f for group in frames for f in (group if isinstance(group, list) else [group])])
        await self.firewall.aclose()

    @property
    def said(self) -> list[str]:
        return list(dict.fromkeys(f.text for f in self.frames if isinstance(f, TTSSpeakFrame)))

    @property
    def errors(self) -> list[str]:
        return [f.error for f in self.frames if isinstance(f, ErrorFrame)]

    @property
    def outputs(self) -> list[str]:
        """The tool results in the LLM's context."""
        return [m["content"] for m in self.context.messages if m.get("role") == "tool" or "async_tool" in str(m.get("content"))]

    def nowhere(self, secret: str) -> None:
        """``secret`` isn't in what the model saw, the context, the events or Pipecat's frames about tool calls."""
        calls = [f for f in self.frames if "FunctionCall" in type(f).__name__]
        for place in (self.llm.seen, [json.dumps(self.context.messages, default=str)], [str(self.runs)], [repr(calls)]):
            assert all(secret not in text for text in place)


def turn(text: str, quiet: float = 0.5) -> list[Any]:
    """One spoken turn, as voice detection and speech to text report it."""
    return [UserStartedSpeakingFrame(), says_words(text), UserStoppedSpeakingFrame(), SleepFrame(quiet)]


def keys(text: str) -> list[Any]:
    return [InputDTMFFrame(button=KeypadEntry(k)) for k in text]


def interrupting(text: str, quiet: float = 0.5) -> list[Any]:
    """A turn that cuts the bot off, as Pipecat does by default when the caller speaks."""
    return [UserStartedSpeakingFrame(), InterruptionFrame(), SleepFrame(0.05), says_words(text), UserStoppedSpeakingFrame(), SleepFrame(quiet)]
