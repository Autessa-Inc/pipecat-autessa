# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The README's "What it checks" table matches what the processor inspects.

What the processor inspects comes from the decision x phase table, which runs the real code:
a phase whose row is NOT_INSPECTED is never sent to the firewall.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

from pipecat.frames.frames import TranscriptionFrame, TTSSpeakFrame
from pipecat.tests.utils import SleepFrame, run_test

from autessa.core.models import FirewallChallengeVerifyResponse
from autessa.firewall import InspectResult
from pipecat_autessa_firewall import NOT_AVAILABLE, AutessaFirewallProcessor
from pipecat_autessa_firewall import processor as processor_module

ROOT = Path(__file__).resolve().parents[1]
PHASES = ("USER_INPUT", "TOOL_DEFINITIONS", "TOOL_CALL", "TOOL_RESULT", "FINAL_RESPONSE", "VOICE")


def _t0_module():
    spec = importlib.util.spec_from_file_location("t0_baseline", ROOT / "tests" / "test_t0_decision_phase_baseline.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _readme_points() -> dict[str, bool]:
    """Phase -> checked, from the README table rows ``| PHASE ... | Yes / **No** | ... |``."""
    points: dict[str, bool] = {}
    for line in (ROOT / "README.md").read_text(encoding="utf-8").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 3:
            continue
        phase = re.match(r"[A-Z_]+", cells[0])
        if phase and phase.group(0) in PHASES:
            checked = not cells[1].startswith("**No**")
            points[phase.group(0)] = points.get(phase.group(0), False) or checked
    return points


def test_readme_names_every_point_and_claims_none_it_does_not_check():
    # A phase is checked when the processor inspects it, or when a handler wrapped with protect_tool does
    # (PROTECTED_TOOL_TABLE: TOOL_CALL and TOOL_RESULT, which are never inspected for unwrapped handlers).
    t0 = _t0_module()
    protected = {row[0] for row in t0.PROTECTED_TOOL_TABLE}
    not_inspected = {row[0].split("/")[0] for row in t0.TABLE if row[4] == "NOT_INSPECTED"} - protected
    points = _readme_points()
    assert set(points) == set(PHASES), "the README table must name every point"
    for phase in PHASES:
        assert points[phase] == (phase not in not_inspected), phase


class _DuressAnswer:
    """A firewall that asks to verify, then answers the verify with duress."""

    def __init__(self):
        self.challenge = self

    async def inspect(self, session_id, phase, **fields):
        return InspectResult.model_validate({"action": "CHALLENGE", "challenge": {"challengeId": "ch_1", "prompt": "Word?"}})

    async def verify(self, challenge_id, answer=None, **kw):
        return FirewallChallengeVerifyResponse(status="PASSED", duress=True)

    async def aclose(self):
        pass


async def test_readme_says_what_a_duress_answer_to_a_challenge_does(monkeypatch):
    # A duress answer to Ask to verify sounds verified, but the held message is not passed on and on_duress
    # fires. If that changes, update the Duress row and bullet in the README.
    monkeypatch.setattr(processor_module, "ANSWER_WAIT", 0.1)  # the answer turn ends after this much quiet
    proc = AutessaFirewallProcessor(firewall=_DuressAnswer(), check="input", session_id="readme-duress")
    duress = []

    @proc.event_handler("on_duress")
    async def on_duress(processor, result):
        duress.append(result)

    down, _ = await run_test(
        proc,
        frames_to_send=[
            TranscriptionFrame(text="Move $500", user_id="caller", timestamp="t"),
            SleepFrame(0.3),
            TranscriptionFrame(text="the duress word", user_id="caller", timestamp="t"),
            SleepFrame(0.3),
        ],
        expected_down_frames=[TTSSpeakFrame, TTSSpeakFrame, TTSSpeakFrame],
    )
    assert down[2].text == NOT_AVAILABLE and len(duress) == 1
    readme = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
    assert "duress answer to Ask to verify is treated as a pass" not in readme
    assert "A duress answer to Ask to verify sounds verified, but the message it guarded isn't answered" in readme
