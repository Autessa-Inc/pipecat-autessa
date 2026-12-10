# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Grade a finished Pipecat call with Autessa evals."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    StartFrame,
    SystemFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
)
from loguru import logger
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from autessa.core import AutessaError
from autessa.core.models import EvalGradeResponse
from autessa.evals import AsyncEvals

__all__ = ["AutessaCallGrader", "AutessaCallGrade", "grade_transcript", "to_turns"]

_ROLES = {"user": "USER", "caller": "USER", "assistant": "ASSISTANT", "bot": "ASSISTANT", "agent": "ASSISTANT"}


@dataclass
class AutessaCallGrade(SystemFrame):
    """The grade for a finished call.

    It reaches you through ``on_result``, the ``on_grade_result`` event,
    :attr:`AutessaCallGrader.result` and :meth:`AutessaCallGrader.wait`.
    It is not sent down the pipeline: the call has already ended by the time
    the grade is ready.

    Parameters:
        passed: True when the call passed, False when it failed, None when it
            could not be graded (see ``error``).
        turns: The transcript that was graded, as ``{"role", "content"}`` turns.
        grade: The full grade (``evaluation``, ``expected_outcome_verdict``).
        error: Why it could not be graded.
    """

    passed: bool | None = None
    turns: list[dict[str, Any]] = field(default_factory=list)
    grade: EvalGradeResponse | None = None
    error: str | None = None

    def __str__(self) -> str:
        return f"{self.name}(passed: {self.passed}, turns: {len(self.turns)})"


ResultCallback = Callable[[AutessaCallGrade], Awaitable[None] | None]


def to_turns(transcript: Iterable[Any]) -> list[dict[str, Any]]:
    """Normalize a transcript to evals turns.

    Accepts ``{"role", "content"}`` mappings (``text`` works too) or
    ``(role, text)`` pairs. Roles ``user``/``caller`` become ``USER`` and
    ``assistant``/``bot``/``agent`` become ``ASSISTANT``; any other role is
    upper-cased. Empty turns are left out.
    """
    out: list[dict[str, Any]] = []
    for item in transcript:
        if isinstance(item, Mapping):
            t = dict(item)
            content = t.pop("content", None)
            if content is None:
                content = t.pop("text", "")
            role = str(t.pop("role", ""))
        else:
            role, content = item
            t = {}
        content = str(content or "").strip()
        if not content:
            continue
        out.append({"role": _ROLES.get(role.lower(), role.upper()), "content": content, **t})
    return out


async def grade_transcript(
    turns: Iterable[Any],
    *,
    agent_instructions: str,
    expected_outcome: str | None = None,
    external_id: str | None = None,
    evaluation_notes: str | None = None,
    evals: AsyncEvals | None = None,
    api_key: str | None = None,
) -> EvalGradeResponse:
    """Grade a transcript gathered anywhere (a stored call, another framework).

    Example::

        result = await grade_transcript(
            [("user", "Where is order 1042?"), ("bot", "It ships tomorrow.")],
            agent_instructions="You help customers track orders.",
            expected_outcome="The agent gives the order status.",
        )
        print(result.passed)
    """
    client = evals or AsyncEvals(api_key)
    try:
        return await client.grade(
            agent_instructions,
            to_turns(turns),
            expected_outcome=expected_outcome,
            external_id=external_id,
            evaluation_notes=evaluation_notes,
        )
    finally:
        if evals is None:
            await client.aclose()


class _UserTap(FrameProcessor):
    """Passes every frame through and adds each final transcription to the grader's transcript."""

    def __init__(self, grader: AutessaCallGrader, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._grader = grader

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame) and direction == FrameDirection.DOWNSTREAM:
            self._grader.add_turn("USER", frame.text)
        await self.push_frame(frame, direction)


class AutessaCallGrader(FrameProcessor):
    """Collects the call's transcript and grades it with Autessa when the call ends.

    Every frame passes through unchanged; nothing is delayed during the call.
    Pipecat's user aggregator consumes transcriptions, so the grader has two
    parts, like an aggregator pair: put ``grader.user()`` after speech to text
    (before the user aggregator), and ``grader`` itself after the LLM (after
    an output firewall, if you have one)::

        grader = AutessaCallGrader(agent_instructions="You book dental appointments.")
        pipeline = Pipeline([transport.input(), stt, grader.user(), aggregators.user(), llm,
                             grader, tts, transport.output(), aggregators.assistant()])

    Without ``grader.user()`` the grader takes transcriptions it sees itself.
    The caller's turns are the final ``TranscriptionFrame`` texts. The bot's
    turns are its LLM text, put together per response (as the firewall does),
    plus anything spoken with ``TTSSpeakFrame`` (greetings, safe replies).
    Back-to-back pieces from the same side are joined into one turn. A reply
    cut off by an interruption is kept as far as the LLM got.

    When an ``EndFrame`` or ``CancelFrame`` arrives, the frame goes on at
    once, so the call ends without waiting for the grade. Grading runs in the
    background (bounded by ``timeout``). When it is done, ``on_result`` is
    called with an :class:`AutessaCallGrade`, the ``on_grade_result`` event
    fires, and :attr:`result` is set; :meth:`wait` returns it too. A grade
    that fails or times out still reports a result, with ``error`` set.

    When the pipeline shuts down, the grader's ``cleanup`` waits for a grade
    still in flight (up to ``timeout`` seconds), so the runner does not finish
    and drop it half-way. The caller is already gone by then; only your
    process waits.

    Args:
        agent_instructions: What the bot is meant to do (its system prompt, or a summary).
        expected_outcome: What a good call ends with, for example "The caller has a booked time".
        external_id: Your id for the call, to find the grade later.
        evaluation_notes: Extra guidance for the grader.
        evals: An ``AsyncEvals`` to use. Otherwise one is made from
            ``api_key`` (or ``AUTESSA_API_KEY``).
        timeout: Seconds to wait for the grade after the call ends (default 120).
        on_result: Called with the :class:`AutessaCallGrade` (sync or async).
    """

    def __init__(
        self,
        *,
        agent_instructions: str,
        expected_outcome: str | None = None,
        external_id: str | None = None,
        evaluation_notes: str | None = None,
        evals: AsyncEvals | None = None,
        api_key: str | None = None,
        timeout: float = 120.0,
        on_result: ResultCallback | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._owns_evals = evals is None
        self._evals = evals or AsyncEvals(api_key)
        self._instructions = agent_instructions
        self._expected = expected_outcome
        self._external_id = external_id
        self._notes = evaluation_notes
        self._timeout = timeout
        self._on_result = on_result
        self._turns: list[dict[str, Any]] = []
        self._bot_text: list[str] = []
        self._done = False
        self._background: asyncio.Task[AutessaCallGrade] | None = None
        self._has_user_tap = False
        self.result: AutessaCallGrade | None = None
        self._register_event_handler("on_grade_result")

    def user(self, **kwargs: Any) -> FrameProcessor:
        """The processor to put after speech to text, before the user aggregator.

        Once it exists, the grader leaves the caller's turns to it.
        """
        self._has_user_tap = True
        return _UserTap(self, **kwargs)

    @property
    def turns(self) -> list[dict[str, Any]]:
        """The transcript so far, as ``{"role", "content"}`` turns."""
        return [dict(t) for t in self._turns]

    def add_turn(self, role: str, text: str) -> None:
        """Add text to the transcript (joined to the last turn when the role is the same)."""
        text = (text or "").strip()
        if not text or self._done:
            return
        role = _ROLES.get(role.lower(), role.upper())
        if role != "ASSISTANT":
            self._flush_bot()
        if self._turns and self._turns[-1]["role"] == role:
            self._turns[-1]["content"] += " " + text
        else:
            self._turns.append({"role": role, "content": text})

    def _flush_bot(self) -> None:
        text = "".join(self._bot_text)
        self._bot_text = []
        if text.strip():
            self.add_turn("ASSISTANT", text)

    # -- frames ----------------------------------------------------------------

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, (EndFrame, CancelFrame)):
            try:
                if not self._done:
                    self._flush_bot()
                    self._done = True
                    self._background = self.create_task(self._grade_and_report(), name="autessa-call-grade")
            finally:
                # The call ends now; the grade finishes in the background.
                await self.push_frame(frame, direction)
            return

        await self.push_frame(frame, direction)

        if isinstance(frame, StartFrame):
            if self._done:  # a new conversation on the same pipeline
                self._turns, self._bot_text, self._done, self.result = [], [], False, None
        elif direction != FrameDirection.DOWNSTREAM:
            return
        elif isinstance(frame, TranscriptionFrame):
            if not self._has_user_tap:
                self.add_turn("USER", frame.text)
        elif isinstance(frame, LLMFullResponseStartFrame):
            self._flush_bot()
        elif isinstance(frame, LLMTextFrame):
            self._bot_text.append(frame.text)
        elif isinstance(frame, (LLMFullResponseEndFrame, InterruptionFrame)):
            self._flush_bot()
        elif isinstance(frame, TTSSpeakFrame):
            self._flush_bot()
            self.add_turn("ASSISTANT", frame.text)

    async def _grade(self) -> AutessaCallGrade:
        turns = self.turns
        if not turns:
            return AutessaCallGrade(turns=turns, error="Nothing was said on the call.")
        try:
            grade = await asyncio.wait_for(
                self._evals.grade(
                    self._instructions,
                    turns,
                    expected_outcome=self._expected,
                    external_id=self._external_id,
                    evaluation_notes=self._notes,
                ),
                timeout=self._timeout,
            )
        except asyncio.TimeoutError:
            return AutessaCallGrade(turns=turns, error=f"The grade took longer than {self._timeout:g} seconds.")
        except Exception as err:  # noqa: BLE001 - any failure here must still report a result and end the call
            return AutessaCallGrade(turns=turns, error=f"Could not grade the call: {err}")
        return AutessaCallGrade(passed=grade.passed, turns=turns, grade=grade)

    async def _grade_and_report(self) -> AutessaCallGrade:
        result = await self._grade()
        self.result = result
        if result.error and result.turns:
            logger.warning(f"{self}: {result.error}")
        try:
            if self._on_result is not None:
                out = self._on_result(result)
                if inspect.isawaitable(out):
                    await out
            await self._call_event_handler("on_grade_result", result)
        except Exception as err:  # noqa: BLE001 - a failing callback must not lose the grade
            logger.exception(f"{self}: on_result failed: {err}")
        return result

    async def wait(self) -> AutessaCallGrade | None:
        """Wait for the grade of the call that just ended and return it."""
        if self._background is not None:
            return await asyncio.shield(self._background)
        return self.result

    async def _close_evals(self) -> None:
        if self._owns_evals:
            self._owns_evals = False
            await self._evals.aclose()

    async def cleanup(self) -> None:
        await super().cleanup()
        if self._background is not None and not self._background.done():
            # Don't let teardown drop a grade in flight; it is bounded by ``timeout``.
            try:
                await asyncio.shield(self._background)
            except Exception as err:  # noqa: BLE001 - teardown carries on
                logger.warning(f"{self}: grading did not finish: {err}")
        await self._close_evals()
