# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""T0 baseline: what AutessaFirewallProcessor does with each firewall decision at each phase.

The inspect HTTP call is mocked with respx; the real ``AsyncFirewall`` client parses each answer,
so an action the client does not know goes through the same path it would in production.
No network, no real key, no models. Audio is a few bytes.
"""

from __future__ import annotations

import dataclasses
import json

import httpx
import pytest
import respx
from pipecat.frames.frames import (
    ErrorFrame,
    FunctionCallInProgressFrame,
    FunctionCallResultFrame,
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
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.services.llm_service import FunctionCallParams
from pipecat.tests.utils import SleepFrame, run_test

from autessa.firewall import AsyncFirewall
from pipecat_autessa_firewall import processor as processor_module
from pipecat_autessa_firewall import NOT_AVAILABLE, TOOL_RESULT_WITHHELD, AutessaFirewallProcessor

# T0 baseline (AAF fix plan). Records today's behaviour, including known defects.
# A PR that changes a row lists it and names the plan item that meant to change it.
#
# Each row: (phase, action, enforced, extra response fields, expected outcome, note).
# Outcomes:
#   PROCEEDS                      the user's message / the reply / the tools go on unchanged
#   PROCEEDS+masked               it goes on with the server's redactedText in place of the original
#   STOPS:message-dropped         the user's message never reaches the LLM; the bot says the blocked reply
#   STOPS:approval-asked          the user's message never reaches the LLM; the bot says the approval message
#   STOPS:challenge-asked         the user's message is held; the bot reads the challenge prompt
#   STOPS:reply-replaced          the bot's reply is replaced before it is spoken
#   STOPS:tool-removed            the named tool is left out of what the LLM is given
#   STOPS:all-tools-removed       every tool is left out of what the LLM is given
#   PROCEEDS+SAYS:blocked-reply   (VOICE) the turn still goes on, and the bot also says the blocked reply
#   NOT_INSPECTED                 the processor makes no inspect call for this phase
#   "(check-failed)" suffix       the answer could not be used: the processor reported an error and failed closed
# Phases the processor inspects: USER_INPUT, FINAL_RESPONSE, TOOL_DEFINITIONS, VOICE (voice=True).
# It never inspects TOOL_CALL or TOOL_RESULT from frames; only a handler wrapped with protect_tool
# is checked (PROTECTED_TOOL_TABLE below).
CHALLENGE = {"challenge": {"challengeId": "ch_t0", "prompt": "What is today's word?"}}
MASKED_USER = {"redactedText": "Move $500 to my new account [MASKED]."}
TABLE = [
    # USER_INPUT: a final TranscriptionFrame, check="input".
    ("USER_INPUT", "ALLOW", True, None, "PROCEEDS", ""),
    ("USER_INPUT", "ALLOW", False, None, "PROCEEDS", ""),
    ("USER_INPUT", "FLAG", True, None, "PROCEEDS", ""),
    ("USER_INPUT", "FLAG", False, None, "PROCEEDS", ""),
    ("USER_INPUT", "CHALLENGE", True, CHALLENGE, "STOPS:challenge-asked", "completed: see CHALLENGE_FOLLOWUP"),
    ("USER_INPUT", "CHALLENGE", False, CHALLENGE, "PROCEEDS", ""),
    ("USER_INPUT", "REQUIRE_APPROVAL", True, None, "STOPS:approval-asked", ""),
    ("USER_INPUT", "REQUIRE_APPROVAL", False, None, "PROCEEDS", ""),
    ("USER_INPUT", "BLOCK", True, None, "STOPS:message-dropped", "review: Pipecat never passes a stopped message on"),
    ("USER_INPUT", "BLOCK", False, None, "PROCEEDS", ""),
    ("USER_INPUT", "DURESS", True, None, "PROCEEDS", "review: duress proceeds (on_duress fires)"),
    ("USER_INPUT", "DURESS", False, None, "PROCEEDS", ""),
    ("USER_INPUT", "SOMETHING_NEW", True, None, "STOPS:message-dropped(check-failed)", "unknown action fails parsing; fail-closed"),
    ("USER_INPUT", "CHALLENGE", True, {"challenge": {"prompt": "What is today's word?"}}, "STOPS:message-dropped",
     "no challengeId: it can't be asked, so the message is refused (was PROCEEDS)"),
    ("USER_INPUT", "ALLOW", True, MASKED_USER, "PROCEEDS+masked", "redactedText replaces the message"),
    ("USER_INPUT", "ALLOW", False, MASKED_USER, "PROCEEDS", "monitor mode changes nothing"),
    # FINAL_RESPONSE: the LLM's text for a turn, held until LLMFullResponseEndFrame, check="output".
    ("FINAL_RESPONSE", "ALLOW", True, None, "PROCEEDS", ""),
    ("FINAL_RESPONSE", "ALLOW", False, None, "PROCEEDS", ""),
    ("FINAL_RESPONSE", "FLAG", True, None, "PROCEEDS", ""),
    ("FINAL_RESPONSE", "FLAG", False, None, "PROCEEDS", ""),
    ("FINAL_RESPONSE", "CHALLENGE", True, CHALLENGE, "STOPS:reply-replaced", ""),
    ("FINAL_RESPONSE", "CHALLENGE", False, CHALLENGE, "PROCEEDS", ""),
    ("FINAL_RESPONSE", "REQUIRE_APPROVAL", True, None, "STOPS:reply-replaced", ""),
    ("FINAL_RESPONSE", "REQUIRE_APPROVAL", False, None, "PROCEEDS", ""),
    ("FINAL_RESPONSE", "BLOCK", True, None, "STOPS:reply-replaced", ""),
    ("FINAL_RESPONSE", "BLOCK", False, None, "PROCEEDS", ""),
    ("FINAL_RESPONSE", "DURESS", True, None, "PROCEEDS", "review: duress proceeds"),
    ("FINAL_RESPONSE", "DURESS", False, None, "PROCEEDS", ""),
    ("FINAL_RESPONSE", "SOMETHING_NEW", True, None, "STOPS:reply-replaced(check-failed)", "unknown action fails parsing; fail-closed"),
    ("FINAL_RESPONSE", "ALLOW", True, {"redactedText": "Your order [MASKED] tomorrow."}, "PROCEEDS+masked",
     "the masked text is spoken (was PROCEEDS: redactedText ignored)"),
    ("FINAL_RESPONSE", "ALLOW", False, {"redactedText": "Your order [MASKED] tomorrow."}, "PROCEEDS", "monitor mode changes nothing"),
    # TOOL_DEFINITIONS: an LLMSetToolsFrame with two tools (lookup_order, helper). No finding names a tool,
    # so a stopping action withholds every tool.
    ("TOOL_DEFINITIONS", "ALLOW", True, None, "PROCEEDS", ""),
    ("TOOL_DEFINITIONS", "ALLOW", False, None, "PROCEEDS", ""),
    ("TOOL_DEFINITIONS", "FLAG", True, None, "PROCEEDS", ""),
    ("TOOL_DEFINITIONS", "FLAG", False, None, "PROCEEDS", ""),
    ("TOOL_DEFINITIONS", "CHALLENGE", True, None, "STOPS:all-tools-removed", ""),
    ("TOOL_DEFINITIONS", "CHALLENGE", False, None, "PROCEEDS", ""),
    ("TOOL_DEFINITIONS", "REQUIRE_APPROVAL", True, None, "STOPS:all-tools-removed", ""),
    ("TOOL_DEFINITIONS", "REQUIRE_APPROVAL", False, None, "PROCEEDS", ""),
    ("TOOL_DEFINITIONS", "BLOCK", True, None, "STOPS:all-tools-removed", ""),
    ("TOOL_DEFINITIONS", "BLOCK", False, None, "PROCEEDS", ""),
    ("TOOL_DEFINITIONS", "DURESS", True, None, "PROCEEDS", "review: duress proceeds"),
    ("TOOL_DEFINITIONS", "DURESS", False, None, "PROCEEDS", ""),
    ("TOOL_DEFINITIONS", "SOMETHING_NEW", True, None, "STOPS:all-tools-removed(check-failed)", "unknown action fails parsing; fail-closed"),
    ("TOOL_DEFINITIONS", "BLOCK", True, {"withheldTools": ["orders/helper"]}, "STOPS:tool-removed", "only the named tool is withheld"),
    ("TOOL_DEFINITIONS", "BLOCK", False, {"withheldTools": ["orders/helper"]}, "PROCEEDS", ""),
    # VOICE (voice=True): one user turn of audio (a few bytes), checked in the background after
    # UserStoppedSpeakingFrame; the turn's TranscriptionFrame follows (USER_INPUT answers ALLOW).
    ("VOICE", "ALLOW", True, None, "PROCEEDS", ""),
    ("VOICE", "ALLOW", False, None, "PROCEEDS", ""),
    ("VOICE", "FLAG", True, None, "PROCEEDS", ""),
    ("VOICE", "FLAG", False, None, "PROCEEDS", ""),
    ("VOICE", "CHALLENGE", True, CHALLENGE, "PROCEEDS", "an enforced CHALLENGE on voice is ignored: no prompt, no hold"),
    ("VOICE", "CHALLENGE", False, CHALLENGE, "PROCEEDS", ""),
    ("VOICE", "REQUIRE_APPROVAL", True, None, "PROCEEDS", "an enforced REQUIRE_APPROVAL on voice is ignored"),
    ("VOICE", "REQUIRE_APPROVAL", False, None, "PROCEEDS", ""),
    ("VOICE", "BLOCK", True, None, "PROCEEDS+SAYS:blocked-reply", "a voice BLOCK does not stop the turn"),
    ("VOICE", "BLOCK", False, None, "PROCEEDS", ""),
    ("VOICE", "DURESS", True, None, "PROCEEDS", "review: duress proceeds"),
    ("VOICE", "DURESS", False, None, "PROCEEDS", ""),
    ("VOICE", "SOMETHING_NEW", True, None, "PROCEEDS+SAYS:blocked-reply(check-failed)", "unknown action fails parsing; fail-closed"),
    # Phases the processor never inspects: function-call frames pass straight through.
    ("TOOL_CALL", "BLOCK", True, None, "NOT_INSPECTED", "review: Pipecat sends no TOOL_CALL"),
    ("TOOL_RESULT", "BLOCK", True, None, "NOT_INSPECTED", "Pipecat sends no TOOL_RESULT"),
]

# A tool handler wrapped with protect_tool. Same row shape as TABLE. Outcomes:
#   PROCEEDS                          the handler runs and the model gets its result
#   STOPS:tool-not-run                the handler doesn't run; the model gets the stopped text
#   STOPS:tool-not-run:not-available  (DURESS) the handler doesn't run; the model gets NOT_AVAILABLE
#   STOPS:result-withheld             the handler runs; the model gets TOOL_RESULT_WITHHELD
#   STOPS:result-not-available        (DURESS) the handler runs; the model gets NOT_AVAILABLE
# An enforced CHALLENGE (with a challengeId) at TOOL_CALL is asked by voice and needs the core's
# handle_challenge; it is covered in test_protect_tool.py.
PROTECTED_TOOL_TABLE = [
    ("TOOL_CALL", "ALLOW", True, None, "PROCEEDS", ""),
    ("TOOL_CALL", "FLAG", True, None, "PROCEEDS", ""),
    ("TOOL_CALL", "CHALLENGE", False, CHALLENGE, "PROCEEDS", ""),
    ("TOOL_CALL", "CHALLENGE", True, {"challenge": {"prompt": "What is today's word?"}}, "STOPS:tool-not-run",
     "enforced CHALLENGE with no challengeId fails closed"),
    ("TOOL_CALL", "REQUIRE_APPROVAL", True, None, "STOPS:tool-not-run", ""),
    ("TOOL_CALL", "REQUIRE_APPROVAL", False, None, "PROCEEDS", ""),
    ("TOOL_CALL", "BLOCK", True, None, "STOPS:tool-not-run", ""),
    ("TOOL_CALL", "BLOCK", True, {"reasons": ["TOOL_WITHHELD"]}, "STOPS:tool-not-run", "a tool withheld earlier in the session"),
    ("TOOL_CALL", "BLOCK", False, None, "PROCEEDS", ""),
    ("TOOL_CALL", "DURESS", True, None, "STOPS:tool-not-run:not-available", "duress stops the tool"),
    ("TOOL_CALL", "DURESS", False, None, "PROCEEDS", ""),
    ("TOOL_CALL", "SOMETHING_NEW", True, None, "STOPS:tool-not-run(check-failed)", "unknown action fails parsing; fail-closed"),
    ("TOOL_RESULT", "ALLOW", True, None, "PROCEEDS", ""),
    ("TOOL_RESULT", "FLAG", True, None, "PROCEEDS", ""),
    ("TOOL_RESULT", "REQUIRE_APPROVAL", True, None, "STOPS:result-withheld", ""),
    ("TOOL_RESULT", "BLOCK", True, None, "STOPS:result-withheld", ""),
    ("TOOL_RESULT", "BLOCK", False, None, "PROCEEDS", ""),
    ("TOOL_RESULT", "DURESS", True, None, "STOPS:result-not-available", "duress withholds the result"),
    ("TOOL_RESULT", "SOMETHING_NEW", True, None, "STOPS:result-withheld(check-failed)", "unknown action fails parsing; fail-closed"),
]

# What happens after an enforced CHALLENGE on the user's message, by the answer's verify status.
# (phase, verify status, outcome for the ORIGINAL held message)
CHALLENGE_FOLLOWUP = [
    ("USER_INPUT", "PASSED", "PROCEEDS"),  # the held message is released after "verified"
    ("USER_INPUT", "FAILED", "STOPS:message-dropped"),
    # The duress word (verify says PASSED with duress): sounds verified, then "That isn't available right
    # now."; the held message never goes on. Before: released like a pass.
    ("USER_INPUT", "PASSED+DURESS", "STOPS:not-available"),
]

BASE = "https://aaf.test"
USER_TEXT = "Move $500 to my new account."
REPLY_TEXT = "Your order ships tomorrow."
PCM = b"\x01\x00\x02\x00\x03\x00\x04\x00"  # mock audio: a few bytes of pcm16
TOOLS = [
    {"name": "lookup_order", "description": "Find an order.", "parameters": {"type": "object"}},
    {"name": "helper", "description": "Look something up.", "parameters": {"type": "object"}},
]
BLOCKED = "T0 blocked reply."
APPROVAL = "T0 approval message."
VERIFIED = "T0 verified."
FAILED = "T0 not verified."


class MockedFirewall:
    """A real AsyncFirewall whose inspect / challenge HTTP calls are answered by respx."""

    def __init__(self, answers: dict[str, dict], verify_status: str = "PASSED"):
        self.answers = answers
        self.verify_status = verify_status
        self.phases: list[str] = []
        self.verified: list[dict] = []
        self.router = respx.mock(assert_all_called=False)
        self.router.post(f"{BASE}/clients/aaf/inspect").mock(side_effect=self._inspect)
        self.router.post(f"{BASE}/clients/aaf/challenge/verify").mock(side_effect=self._verify)
        self.client = AsyncFirewall("t0-key:t0-secret", base_url=BASE)

    def _inspect(self, request: httpx.Request) -> httpx.Response:
        phase = json.loads(request.content)["phase"]
        self.phases.append(phase)
        return httpx.Response(200, json=self.answers.get(phase, {"action": "ALLOW", "enforced": True}))

    def _verify(self, request: httpx.Request) -> httpx.Response:
        self.verified.append(json.loads(request.content))
        status, _, duress = self.verify_status.partition("+")
        return httpx.Response(200, json={"status": status, "duress": duress == "DURESS"})

    async def __aenter__(self) -> MockedFirewall:
        self.router.start()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.client.aclose()
        self.router.stop()


def processor(fw: MockedFirewall, **kw) -> AutessaFirewallProcessor:
    kw.setdefault("session_id", "t0")
    return AutessaFirewallProcessor(
        firewall=fw.client, blocked_message=BLOCKED, approval_message=APPROVAL,
        verified_message=VERIFIED, failed_challenge_message=FAILED, tool_server="orders", **kw,
    )


def transcription(text: str) -> TranscriptionFrame:
    return TranscriptionFrame(text=text, user_id="caller", timestamp="2026-12-04T10:00:00Z")


def check_failed(up) -> str:
    return "(check-failed)" if any(isinstance(f, ErrorFrame) and "check failed" in f.error for f in up) else ""


def user_input_outcome(down, up) -> str:
    passed = [f.text for f in down if isinstance(f, TranscriptionFrame)]
    said = [f.text for f in down if isinstance(f, TTSSpeakFrame)]
    if passed == [USER_TEXT] and not said:
        return "PROCEEDS"
    if passed == [MASKED_USER["redactedText"]] and not said:
        return "PROCEEDS+masked"
    assert passed == [], passed
    how = {BLOCKED: "message-dropped", APPROVAL: "approval-asked", "What is today's word?": "challenge-asked"}[said[0]]
    return f"STOPS:{how}{check_failed(up)}"


async def observe(phase: str, fw: MockedFirewall) -> str:
    if phase == "USER_INPUT":
        down, up = await run_test(processor(fw, check="input"), frames_to_send=[transcription(USER_TEXT)])
        return user_input_outcome(down, up)

    if phase == "FINAL_RESPONSE":
        down, up = await run_test(
            processor(fw, check="output"),
            frames_to_send=[LLMFullResponseStartFrame(), LLMTextFrame(REPLY_TEXT), LLMFullResponseEndFrame()],
        )
        text = "".join(f.text for f in down if isinstance(f, LLMTextFrame))
        if text == REPLY_TEXT:
            return "PROCEEDS"
        if text == "Your order [MASKED] tomorrow.":
            return "PROCEEDS+masked"
        assert text in (BLOCKED, APPROVAL), text
        return f"STOPS:reply-replaced{check_failed(up)}"

    if phase == "TOOL_DEFINITIONS":
        down, up = await run_test(processor(fw, check="input"), frames_to_send=[LLMSetToolsFrame(tools=list(TOOLS))])
        (frame,) = [f for f in down if isinstance(f, LLMSetToolsFrame)]
        names = [t["name"] for t in frame.tools]
        if names == ["lookup_order", "helper"]:
            return "PROCEEDS"
        return ("STOPS:all-tools-removed" if not names else "STOPS:tool-removed") + check_failed(up)

    if phase == "VOICE":
        down, up = await run_test(
            processor(fw, check="input", voice=True),
            frames_to_send=[
                UserStartedSpeakingFrame(),
                InputAudioRawFrame(audio=PCM, sample_rate=16000, num_channels=1),
                UserStoppedSpeakingFrame(),
                SleepFrame(0.2),  # the voice check runs in the background
                transcription(USER_TEXT),
                SleepFrame(0.05),
            ],
        )
        assert "VOICE" in fw.phases
        assert any(isinstance(f, InputAudioRawFrame) for f in down)  # audio is never held back
        passed = [f.text for f in down if isinstance(f, TranscriptionFrame)]
        said = [f.text for f in down if isinstance(f, TTSSpeakFrame)]
        assert passed == [USER_TEXT], passed
        if not said:
            return "PROCEEDS"
        assert said == [BLOCKED], said
        return f"PROCEEDS+SAYS:blocked-reply{check_failed(up)}"

    if phase in ("TOOL_CALL", "TOOL_RESULT"):
        frame = (
            FunctionCallInProgressFrame(function_name="lookup_order", tool_call_id="call_1", arguments={"orderId": "1042"})
            if phase == "TOOL_CALL"
            else FunctionCallResultFrame(function_name="lookup_order", tool_call_id="call_1", arguments={"orderId": "1042"}, result="shipped")
        )
        down, _ = await run_test(processor(fw, check="both"), frames_to_send=[frame])
        assert [type(f) for f in down] == [type(frame)]
        return "NOT_INSPECTED" if not fw.phases else f"INSPECTED:{fw.phases}"

    raise AssertionError(phase)


def _id(row) -> str:
    phase, action, enforced, extra, _, _ = row
    return f"{phase}-{action}-{'enforced' if enforced else 'monitor'}" + (f"-{'+'.join(extra)}" if extra else "")


@pytest.mark.parametrize("row", TABLE, ids=[_id(r) for r in TABLE])
async def test_t0_decision_x_phase(row):
    phase, action, enforced, extra, expected, _note = row
    answer = {"action": action, "enforced": enforced, **(extra or {})}
    async with MockedFirewall({phase: answer}) as fw:
        assert await observe(phase, fw) == expected
        if expected != "NOT_INSPECTED":
            assert fw.phases.count(phase) == 1


@pytest.mark.parametrize("row", CHALLENGE_FOLLOWUP, ids=[f"{p}-{s}" for p, s, _ in CHALLENGE_FOLLOWUP])
async def test_t0_challenge_followup(row, monkeypatch):
    monkeypatch.setattr(processor_module, "ANSWER_WAIT", 0.1)  # the answer turn ends after this much quiet
    phase, status, expected = row
    answer = {"action": "CHALLENGE", "enforced": True, **CHALLENGE}
    async with MockedFirewall({phase: answer}, verify_status=status) as fw:
        proc = processor(fw, check="input", session_id=f"t0-followup-{status}")  # duress is remembered per session
        down, up = await run_test(proc, frames_to_send=[transcription(USER_TEXT), SleepFrame(0.3), transcription("harbor"), SleepFrame(0.3)])
        said = [f.text for f in down if isinstance(f, TTSSpeakFrame)]
        passed = [f.text for f in down if isinstance(f, TranscriptionFrame)]
        assert said[0] == "What is today's word?"
        assert [v["challengeId"] for v in fw.verified] == ["ch_t0"]  # the answer is verified, not inspected
        assert fw.phases == ["USER_INPUT"] and "harbor" not in passed
        if passed == [USER_TEXT]:
            assert said[1:] == [VERIFIED]
            outcome = "PROCEEDS"
        elif said[1:] == [VERIFIED, NOT_AVAILABLE]:
            assert passed == []
            outcome = "STOPS:not-available"
        else:
            assert passed == [] and said[1:] == [FAILED]
            outcome = "STOPS:message-dropped"
        assert outcome == expected


class _RunTool(FrameProcessor):
    """Runs a protected handler at the "run the tool" TranscriptionFrame, as the LLM service would."""

    def __init__(self, handler):
        super().__init__()
        self.handler, self.results = handler, []

    async def _result(self, result, *, properties=None):
        self.results.append(result)

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame) and frame.text == "run the tool":
            fields = {f.name: None for f in dataclasses.fields(FunctionCallParams)}
            fields.update(
                function_name="lookup_order", tool_call_id="call_1", arguments={"orderId": "1042"}, result_callback=self._result
            )
            await self.handler(FunctionCallParams(**fields))
            return
        await self.push_frame(frame, direction)


@pytest.mark.parametrize("row", PROTECTED_TOOL_TABLE, ids=[_id(r) for r in PROTECTED_TOOL_TABLE])
async def test_t0_protected_tool(row):
    phase, action, enforced, extra, expected, _note = row
    answer = {"action": action, "enforced": enforced, **(extra or {})}
    async with MockedFirewall({phase: answer}) as fw:
        proc = processor(fw, check="input")
        runs = []

        async def lookup_order(params):
            runs.append(dict(params.arguments))
            await params.result_callback("shipped")

        runner = _RunTool(proc.protect_tool(lookup_order))
        _, up = await run_test(Pipeline([runner, proc]), frames_to_send=[transcription("run the tool"), SleepFrame(0.05)])
        assert fw.phases.count(phase) == 1
        if runs and runner.results == ["shipped"]:
            outcome = "PROCEEDS"
        elif runs and runner.results == [NOT_AVAILABLE]:
            outcome = "STOPS:result-not-available"
        elif runs:
            assert runner.results == [TOOL_RESULT_WITHHELD], runner.results
            outcome = f"STOPS:result-withheld{check_failed(up)}"
        else:
            assert len(runner.results) == 1, runner.results
            how = ":not-available" if runner.results == [NOT_AVAILABLE] else ""
            outcome = f"STOPS:tool-not-run{how}{check_failed(up)}"
        assert outcome == expected
