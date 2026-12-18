# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""``play``: one step of a conversation through the real processor, the real client and a stand-in server."""

from __future__ import annotations

import asyncio
import dataclasses
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from pipecat.frames.frames import (
    ErrorFrame,
    InputAudioRawFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMSetToolsFrame,
    LLMTextFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.pipeline.pipeline import Pipeline
from pipecat.services.llm_service import FunctionCallParams
from pipecat.tests.utils import SleepFrame, run_test

from autessa.firewall import AsyncFirewall
from autessa.firewall.testing import ScenarioServer
from pipecat_autessa_firewall import AutessaFirewallProcessor
from pipecat_autessa_firewall import processor as processor_module

TOOL_SETTINGS = {"toolType": "tool_type", "toolGated": "tool_gated", "toolDisclosure": "tool_disclosure"}


@pytest.fixture(autouse=True)
def quick_answer_wait(monkeypatch):
    # The caller's turn ends after ANSWER_WAIT seconds of quiet while a question waits; keep tests quick.
    monkeypatch.setattr(processor_module, "ANSWER_WAIT", 0.1)


@dataclass
class Seen:
    """What came out of one step."""

    passed_on: list[str] = field(default_factory=list)  # messages the LLM gets
    said: list[str] = field(default_factory=list)  # what the bot says of its own
    reply: str | None = None  # the bot's reply, after its check
    ran: bool = False  # the tool ran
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


def _say(text):
    return TranscriptionFrame(text=text, user_id="caller", timestamp="2026-12-16T10:00:00Z")


async def _play(
    server: ScenarioServer, send: dict[str, Any], *, answers=(), session_id="call-000001", subject_id="member-1",
    client: dict[str, Any] | None = None, **options: Any,
) -> Seen:
    """Send one step (an inspect request's fields), then the caller's ``answers``, each as a turn of its own."""
    phase, seen = send["phase"], Seen()
    servers = {t.get("server") for t in send.get("tools") or []} | {send.get("toolServer")} - {None}
    options.setdefault("tool_server", next(iter(servers), None))
    options.setdefault("check", "both")
    http = httpx.AsyncClient(transport=server.transport)
    fw = AsyncFirewall("k:s", base_url="https://aaf.test", max_attempts=1, http_client=http, **(client or {}))
    proc = AutessaFirewallProcessor(
        firewall=fw, session_id=session_id, subject_id=subject_id, voice=phase == "VOICE", **options
    )

    @proc.event_handler("on_blocked")
    async def on_blocked(processor, blocked_phase, result):
        seen.stopped.append(blocked_phase)

    pipeline: FrameProcessor = proc
    runner = None
    if phase == "USER_INPUT":
        frames = [_say(send["text"])]
    elif phase == "FINAL_RESPONSE":
        frames = [LLMFullResponseStartFrame(), LLMTextFrame(send["text"]), LLMFullResponseEndFrame()]
    elif phase == "TOOL_DEFINITIONS":
        frames = [LLMSetToolsFrame(tools=list(send["tools"]))]
    elif phase == "VOICE":
        audio = InputAudioRawFrame(audio=b"\x01\x00" * 8, sample_rate=16000, num_channels=1)
        frames = [UserStartedSpeakingFrame(), audio, UserStoppedSpeakingFrame(), SleepFrame(0.1)]
    else:

        async def tool(params):
            seen.ran = True
            await params.result_callback(send.get("result", "done"))

        settings = {name: send[k] for k, name in TOOL_SETTINGS.items() if k in send}
        runner = _RunTool(proc.protect_tool(tool, **settings), send["toolName"], send.get("args") or {})
        pipeline = Pipeline([runner, proc])
        frames = [_say("run the tool"), SleepFrame(0.1)]
    for answer in answers:
        frames += [SleepFrame(0.25), _say(answer), SleepFrame(0.25)]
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


@pytest.fixture
def play():
    return _play
