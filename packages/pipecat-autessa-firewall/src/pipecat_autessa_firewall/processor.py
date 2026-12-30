# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Autessa AI Application Firewall as a Pipecat frame processor."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import functools
import io
import json
import uuid
import wave
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from loguru import logger
from pipecat.frames import frames as _frames
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    InputDTMFFrame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMMessagesAppendFrame,
    LLMMessagesUpdateFrame,
    LLMRunFrame,
    LLMSetToolsFrame,
    LLMTextFrame,
    StartFrame,
    TranscriptionFrame,
    TranslationFrame,
    TTSSpeakFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMUserAggregator
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from pydantic import PrivateAttr, RootModel

from autessa.firewall import (
    DEFAULT_SAFE_REPLY,
    RESULT_NOT_KEPT,
    STEP_STILL_HELD,
    UNCHECKED_RESULT,
    AsyncAskToVerify,
    AsyncFirewall,
    CheckOptions,
    Decision,
    InspectResult,
    ToolRun,
    VerifyAnswer,
    VerifyQuestion,
    WaitingCall,
    check_conversation_id,
    decide,
    fail_mode_applies,
    is_never_mind,
    is_signed_session_id,
)

__all__ = ["AutessaFirewallProcessor", "tool_definitions_from", "without_tools"]

Check = Literal["input", "output", "both"]
ToolHandler = Callable[[Any], Awaitable[None]]

DEFAULT_TIMEOUT = 30.0
#: Tries for one check. Fewer than the SDK's own, because the caller hears silence meanwhile.
MAX_ATTEMPTS = 2
DEFAULT_QUESTION = "Before I go on, I need to verify you."
_AGAIN = {"WRONG_ANSWER": "That didn't match.", "EXPIRED": "That took too long."}
#: Seconds of quiet (no new final transcript, and the caller not speaking) that end the caller's turn
#: while a question waits. Speech to text can send one answer as several final pieces; every piece
#: until then is part of the same answer, which is verified once.
ANSWER_WAIT = 1.0
#: The same while no piece has come yet: speech to text can be this late.
LATE_WORDS = 3.0
#: A code from the keypad ends with "#", or after this many seconds without another key.
KEYPAD_PAUSE = 4.0
#: How long the same code is still kept back when Pipecat's ``DTMFAggregator`` sends it as a transcript.
KEYPAD_ECHO = 10.0
#: The longest a tool's result waits for the caller's turn to end, when that turn's words are not passed on.
RESULT_WAIT = 8.0
#: What the model reads after the caller cut off a call by answering its question. It says nothing about the answer.
_ANSWERED = "[The caller has answered the verification question. If they still want this, make the same call again.]"
_DECLINED = "[The caller doesn't want to verify now, so this wasn't done.]"
#: A provisional transcript of eager turn strategies (Pipecat 1.17+), or None on older Pipecat.
_EAGER_TRANSCRIPTION = getattr(_frames, "EagerTranscriptionFrame", None)
#: Frames that can make the context aggregator after this processor run the LLM. Before passing one on,
#: the processor checks the tools on that aggregator's context, so the LLM is never offered an unchecked tool.
_STARTS_LLM_RUN: tuple[type, ...] = tuple(
    cls
    for cls in (
        TranscriptionFrame,
        LLMRunFrame,
        LLMMessagesAppendFrame,
        LLMMessagesUpdateFrame,
        getattr(_frames, "LLMMessagesTransformFrame", None),
    )
    if cls is not None
)
#: How far down the pipeline to look for the user context aggregator.
_CONTEXT_SEARCH_LIMIT = 50


def _schema_of(obj: Any) -> dict[str, Any]:
    properties = getattr(obj, "properties", None) or {}
    required = list(getattr(obj, "required", None) or [])
    schema: dict[str, Any] = {"type": "object", "properties": dict(properties)}
    if required:
        schema["required"] = required
    return schema


def _given(tools: Any) -> bool:
    return tools is not None and type(tools).__name__ not in ("NotGiven", "_NotGiven")


def tool_definitions_from(
    tools: Any, *, server: str | Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    """Turn Pipecat tools into firewall tool definitions ``{name, description, inputSchema}``.

    Accepts a ``ToolsSchema``, a list of ``FunctionSchema`` objects, direct
    functions, or plain dicts (``{"name", "description", "parameters"}``, a
    ``{"type": "function", "function": {...}}`` wrapper, or ``input_schema``).
    ``server`` is the MCP server they are on, or a dict with the server of each.
    """
    if not _given(tools):
        return []
    items: list[Any] = []
    if hasattr(tools, "standard_tools"):
        items.extend(tools.standard_tools or [])
        custom = getattr(tools, "custom_tools", None) or {}
        for group in custom.values():
            items.extend(group or [])
    elif isinstance(tools, Mapping):
        items.append(tools)
    elif isinstance(tools, Iterable) and not isinstance(tools, (str, bytes)):
        items.extend(tools)
    else:
        items.append(tools)

    out: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, Mapping):
            fn = item.get("function") if isinstance(item.get("function"), Mapping) else item
            name = fn.get("name")
            if not name:
                continue
            schema = fn.get("parameters") or fn.get("input_schema") or fn.get("inputSchema") or {}
            d = {"name": str(name), "description": str(fn.get("description") or ""), "inputSchema": dict(schema)}
        elif hasattr(item, "to_function_schema"):
            schema_obj = item.to_function_schema()
            d = {"name": schema_obj.name, "description": schema_obj.description or "", "inputSchema": _schema_of(schema_obj)}
        elif hasattr(item, "name") and hasattr(item, "properties"):
            d = {"name": item.name, "description": getattr(item, "description", "") or "", "inputSchema": _schema_of(item)}
        elif callable(item):
            doc = (getattr(item, "__doc__", None) or "").strip().splitlines()
            d = {"name": item.__name__, "description": doc[0] if doc else "", "inputSchema": {"type": "object"}}
        else:
            continue
        on = server.get(str(d["name"])) if isinstance(server, Mapping) else server
        if on:
            d["server"] = on
        out.append(d)
    return out


def _tool_name(item: Any) -> str | None:
    if isinstance(item, Mapping):
        fn = item.get("function") if isinstance(item.get("function"), Mapping) else item
        name = fn.get("name")
        return str(name) if name else None
    if hasattr(item, "to_function_schema"):
        return str(item.to_function_schema().name)
    name = getattr(item, "name", None) or getattr(item, "__name__", None)
    return str(name) if name else None


def without_tools(tools: Any, names: set[str]) -> Any:
    """``tools`` with the named tools left out, in the same format it came in.

    Works for a ``ToolsSchema``, a list of tools, or a single tool (which
    becomes an empty list when it is withheld).
    """
    if not names or not _given(tools):
        return tools
    if hasattr(tools, "standard_tools"):
        kept = [t for t in (tools.standard_tools or []) if _tool_name(t) not in names]
        custom = {
            kind: [t for t in group or [] if _tool_name(t) not in names]
            for kind, group in (getattr(tools, "custom_tools", None) or {}).items()
        }
        out = type(tools)(standard_tools=kept, custom_tools={k: g for k, g in custom.items() if g} or None)
        # So that the LLM service still finds the handlers of the ones that stay.
        functions = getattr(tools, "direct_functions", None)
        if functions and hasattr(out, "_direct_functions"):
            out._direct_functions = [d for d in functions if d.name not in names]
        return out
    if isinstance(tools, Mapping):
        return [] if _tool_name(tools) in names else tools
    if isinstance(tools, Iterable) and not isinstance(tools, (str, bytes)):
        return [t for t in tools if _tool_name(t) not in names]
    return [] if _tool_name(tools) in names else tools


def _no_tools(tools: Any) -> Any:
    return type(tools)(standard_tools=[]) if hasattr(tools, "standard_tools") else []


def _wav(pcm: bytes, sample_rate: int, channels: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()


def _jsonable(value: Any) -> Any:
    """``value`` as plain JSON types, for a TOOL_CALL's args or a TOOL_RESULT."""
    try:
        return json.loads(json.dumps(value, default=str))
    except (TypeError, ValueError):
        return str(value)


class _Output(RootModel[Any]):
    """What a tool gave back, as plain JSON. It is checked, and can wait, in this form."""

    _original: Any = PrivateAttr(None)


def _output(original: Any) -> _Output:
    output = _Output(_jsonable(original))
    output._original = original
    return output


def _same(a: Any, b: Any) -> bool:
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def _question_text(question: VerifyQuestion) -> str:
    return " ".join(filter(None, [_AGAIN.get(question.again or ""), question.prompt or DEFAULT_QUESTION]))


def _seconds_left(question: VerifyQuestion) -> float:
    """How long a question can still be answered, between 1 and 10 minutes."""
    try:
        ends = datetime.fromisoformat(str(question.expires_at))
        left = (ends if ends.tzinfo else ends.replace(tzinfo=UTC)).timestamp() - datetime.now().timestamp()
    except ValueError:
        return 600.0
    return min(600.0, max(60.0, left))


class _EmptyUserTurns:
    """The user context aggregator's ``EmptyUserTurnConfig``, off for a turn whose words this processor kept back.

    Pipecat runs the LLM for a turn that cut the bot off and left no transcript, with a prompt to ask the
    caller to repeat. A stopped message and a verification answer look like that to the aggregator, but they were
    heard: the processor says what there is to say, and running the LLM would cut it off.
    """

    def __init__(self, config: Any, kept_back: Callable[[], bool]) -> None:
        self.config = config
        self._kept_back = kept_back

    def __getattr__(self, name: str) -> Any:
        return getattr(self.__dict__["config"], name)

    @property
    def interrupted_prompt(self) -> str | None:
        return None if self._kept_back() else self.config.interrupted_prompt

    @property
    def idle_prompt(self) -> str | None:
        return None if self._kept_back() else self.config.idle_prompt


@dataclass
class _Asking:
    """The caller is being asked to verify for one tool call.

    While the processor has one of these, nothing the caller says or types is passed on: also not while an answer is
    checked, or between two questions.
    """

    question: VerifyQuestion | None = None  # the one that is open
    answer: asyncio.Future[VerifyAnswer] | None = None
    parts: list[str] = field(default_factory=list)
    keys: str = ""
    typing: bool = False  # they use the keypad, so what is heard meanwhile doesn't count
    left: bool = False  # the tool call is gone, and nobody waits any more


class _NoResult(Exception):
    """The handler ended without giving a result. It can still do that later."""


class AutessaFirewallProcessor(FrameProcessor):
    """Checks a Pipecat conversation with the Autessa firewall, and does what the firewall's answer says.

    Put one instance after speech-to-text to check what the user says
    (``check="input"``), and one after the LLM to check what the bot says
    (``check="output"``). Give both the same ``session_id``.

    What it does:

    * **User input:** each final ``TranscriptionFrame`` is checked as
      ``USER_INPUT`` before it reaches the LLM. A stopped message is dropped,
      the LLM's context gets a short note in its place, and the bot says the
      reply from the agent's config. An ``EagerTranscriptionFrame`` is
      dropped, so nothing reaches the LLM before its committed transcript is
      checked.
    * **Bot output:** the LLM's text for a turn is held until the turn ends,
      then checked as ``FINAL_RESPONSE``. A stopped reply is replaced with the
      config's reply (or dropped with ``drop_blocked=True``). When something
      had to be taken out, the rest is said.
    * **Voice** (``voice=True``): the user's audio for each turn is checked
      as ``VOICE`` for cloned or synthetic voices, in the background. It never
      stops the turn: the firewall applies it at the next protected tool.
    * **Tool definitions:** tools passed as ``tools=`` (checked at start),
      tools in an ``LLMSetToolsFrame`` and the tools on the LLM's context are
      checked as ``TOOL_DEFINITIONS`` when they or the agent's settings
      change. The context's tools are checked wherever the context passes this
      processor (an ``LLMContextFrame``, either way), and, by a processor
      before the user context aggregator (the input processor in the usual
      layout), at start and before each frame that can make that aggregator
      run the LLM. The tools the firewall withholds are taken off the frame or
      the context; the rest go through. :attr:`withheld_tools` lists the names
      withheld now.
    * **Tool calls** (opt-in, per handler): wrap a handler with
      :meth:`protect_tool` when you register it. Pipecat gives a frame
      processor no way to stop a tool call, so a handler you don't wrap is
      never stopped.
    * **Verification:** when a protected tool has to wait for the caller to
      verify, the bot asks, and the caller's next turn or the digits they
      enter on the keypad are the answer. It goes only to the firewall. They
      are asked again after a wrong answer. Needs a ``subject_id``, and a
      processor that hears the caller.

    When something is only recorded (``MONITOR``), the conversation goes on
    as it is.

    Event handlers: ``on_result(processor, phase, result)`` for every check of
    a message, a reply, the voice, a tool call and a tool result,
    ``on_blocked(processor, phase, result)`` when a step is stopped, and
    ``on_tool_run(processor, tool_name, run)`` after every protected tool call:
    the ``ToolRun`` says how verifying ended and why somebody can't.

    Args:
        firewall_id: Which external agent this is: its firewall config in
            Autessa decides. Defaults to ``AUTESSA_FIREWALL_ID``. Without one
            nothing can be checked, so every step is stopped.
        session_id: Your conversation id, at least 8 characters, different for
            each call. Give the input and output processors the same one. Left
            out, a random UUID is made for each conversation (at every
            ``StartFrame``). An id that can't stand for one conversation
            (``demo``, for example) raises a ``ValidationError``.
        subject_id: Your own id for the caller, the same one for the whole
            call. Take it from your server, never from the browser or the
            model: Autessa can't check that it is the right person. Without it
            nobody can verify, and limits for each person can't count.
        call_id: On a phone call to an Autessa number: the one you got when the
            call started. Without it, what was heard on the call can't hold a
            tool, and a message is charged twice.
        spoken: The person speaks (True, the default). A question is then
            worded for it.
        origin: Where the person is: ``ip``, ``country``, ``userAgent``.
        check: ``input``, ``output`` or ``both`` (when one instance sees both).
        firewall: An ``AsyncFirewall`` to use, for example one with a
            ``session_secret``. Otherwise one is made from ``api_key`` (or
            ``AUTESSA_API_KEY``) and ``timeout``.
        blocked_message: What the bot says for a stopped message or reply when
            the firewall sends no reply of its own.
        drop_blocked: Say nothing for a stopped message or reply.
        voice: Also check the user's voice each turn.
        tools: Tools to check at start (any Pipecat tools format).
        tool_server: The name of the MCP server the tools come from, or a dict
            with the server of each tool that is on one. Leave it out for
            tools of your own app.
        fail_open: Let a step through when Autessa can't be reached, times out
            or fails. False (the default) stops it. Any other error (a wrong
            key, a refused session, an answer that isn't a verdict, a step
            that was already held) always stops the step. Either way an
            ``ErrorFrame`` goes upstream.
        ask: Ask the caller to verify your own way: gets a ``VerifyQuestion``
            and returns the answer (a text or a ``VerifyAnswer``), or None for
            never mind. Can be a coroutine function. Left out, the bot asks.
        question_text: What the bot says for a ``VerifyQuestion``, to word it
            yourself.
        timeout: The most seconds one check may take, a second try included
            (default 30). The caller hears silence meanwhile. A
            check with an AI review can take about 20, so with less than 25
            you can miss a BLOCK. For a client of your own, set it there.
    """

    def __init__(
        self,
        *,
        firewall_id: str | None = None,
        session_id: str | None = None,
        subject_id: str | None = None,
        call_id: str | None = None,
        spoken: bool = True,
        origin: Mapping[str, Any] | None = None,
        check: Check = "both",
        firewall: AsyncFirewall | None = None,
        api_key: str | None = None,
        blocked_message: str = DEFAULT_SAFE_REPLY,
        drop_blocked: bool = False,
        voice: bool = False,
        tools: Any = None,
        tool_server: str | Mapping[str, str] | None = None,
        fail_open: bool = False,
        ask: AsyncAskToVerify | None = None,
        question_text: Callable[[VerifyQuestion], str] | None = None,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        if check not in ("input", "output", "both"):
            raise ValueError("check must be input, output or both.")
        if timeout is not None and timeout <= 0:
            raise ValueError("timeout must be more than 0.")
        if timeout is not None and firewall is not None:
            raise ValueError("Set the timeout on the AsyncFirewall you pass.")
        if session_id is not None and not is_signed_session_id(session_id):
            check_conversation_id(session_id)
        self._owns_firewall = firewall is None
        self._fw = firewall or AsyncFirewall(
            api_key, firewall_id=firewall_id, timeout=timeout or DEFAULT_TIMEOUT, max_attempts=MAX_ATTEMPTS
        )
        self.firewall_id = self._fw.firewall_id if firewall_id is None else firewall_id
        if not (self.firewall_id or "").strip():
            logger.error(
                "The Autessa firewall has no firewall_id, so every step will be stopped. Pass firewall_id=, or set "
                "AUTESSA_FIREWALL_ID. It is on the agent's page in Autessa."
            )
        self._fixed_session = session_id
        self.session_id = session_id or str(uuid.uuid4())
        self.withheld_tools: set[str] = set()
        self._check = check
        self._subject_id = subject_id
        self._call_id = call_id
        self._spoken = spoken
        self._origin = origin
        self._blocked_message = blocked_message
        self._drop_blocked = drop_blocked
        self._voice = voice
        self._tools = tools
        self._tool_server = tool_server
        self._fail_open = fail_open
        self._ask = ask
        self._question_text = question_text or _question_text
        #: The tools of a list that was withheld as a whole. Pipecat keeps nothing in place of an empty list.
        self._emptied: Any = None
        self._started = False
        self._tasks: set[asyncio.Task] = set()
        # output aggregation
        self._holding = False
        self._held: list[Frame] = []
        self._text: list[str] = []
        # verification
        self._asking: _Asking | None = None
        self._answer_timer: asyncio.Task | None = None
        self._leave_timer: asyncio.TimerHandle | None = None
        self._last_code: tuple[str, float] = ("", 0.0)
        self._caller_speaking = False
        self._kept_back = False  # words of the caller's current turn are being checked, or were not passed on
        self._turn_over = asyncio.Event()  # cleared while the context aggregator has a caller's turn open
        self._turn_over.set()
        # voice state
        self._user_speaking = False
        self._audio = bytearray()
        self._audio_rate = 16000
        self._audio_channels = 1
        for event in ("on_result", "on_blocked", "on_tool_run"):
            self._register_event_handler(event)

    @property
    def firewall(self) -> AsyncFirewall:
        return self._fw

    # -- checks --------------------------------------------------------------

    def _about(self) -> CheckOptions:
        """What every check says about the conversation."""
        about: CheckOptions = {"voice": self._spoken}
        if self.firewall_id is not None:
            about["firewall_id"] = self.firewall_id
        if self._subject_id is not None:
            about["subject_id"] = self._subject_id
        if self._call_id is not None:
            about["call_id"] = self._call_id
        if self._origin is not None:
            about["origin"] = self._origin
        return about

    async def _check_step(self, phase: str, **fields: Any) -> tuple[InspectResult, Decision]:
        """Check a message, a reply or the voice, and say what to do about it.

        A check that can't be made is a BLOCK, unless ``fail_open`` applies.
        """
        try:
            result = await self._fw.inspect(self.session_id, phase, **self._about(), **fields)  # type: ignore[arg-type]
        except Exception as err:  # noqa: BLE001 - whatever went wrong, the step wasn't checked
            passes = await self._report_failure(phase, err)
            action = "ALLOW" if passes else "BLOCK"
            result = InspectResult.model_validate({"action": action, "enforced": True, "reasons": ["FIREWALL_ERROR"]})
        await self._call_event_handler("on_result", phase, result)
        verdict = result if result.safe_reply else result.model_copy(update={"safe_reply": self._blocked_message})
        d = decide(verdict, phase=phase)
        if not d.proceed and not (phase == "FINAL_RESPONSE" and result.action == "REDACT"):
            await self._call_event_handler("on_blocked", phase, result)
        return result, d

    async def _report_failure(self, phase: str, err: Exception) -> bool:
        """Send an ``ErrorFrame`` about a check that couldn't be made. True when the step goes on without it."""
        passes = self._fail_open and fail_mode_applies(err)
        held = getattr(err, "code", None) == STEP_STILL_HELD
        # The reason a question or an answer failed can quote what the caller said.
        why = "the caller had to verify, and that couldn't be finished" if held else str(err) or type(err).__name__
        message = f"Autessa firewall check failed ({phase}): {why}"
        if self._fail_open and not passes:
            message += " fail_open doesn't apply here: the step was stopped."
        if held:
            await self.push_error(message)
        else:
            await self.push_error(message, exception=err)
        return passes

    async def _start_session(self) -> None:
        """Get the signed session id before the caller speaks, so the first turn doesn't wait for it."""
        try:
            await self._fw.sessions.get(self.session_id, self._subject_id)
        except Exception as err:  # noqa: BLE001 - the first check tries again, and reports what is wrong
            logger.debug(f"{self}: no firewall session yet ({type(err).__name__})")

    def _run(self, coroutine: Coroutine[Any, Any, None], name: str) -> asyncio.Task:
        """Run ``coroutine`` in the background until it ends or the processor is cleaned up."""
        task = self.create_task(coroutine, f"{self}::{name}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _say(self, text: str | None) -> None:
        if text:
            await self.push_frame(TTSSpeakFrame(text))

    # -- frames ----------------------------------------------------------------

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, StartFrame):
            if self._fixed_session is None and self._started:
                self.session_id = str(uuid.uuid4())
            self._started = True
            self._emptied = None
            self._kept_back = False
            self._turn_over.set()
            self._watch_empty_turns()
            await self.push_frame(frame, direction)
            if self._tools is not None:
                await self._offered(self._tools)
            await self._check_downstream_context_tools()
            self._run(self._start_session(), "start_session")
            return

        if isinstance(frame, LLMContextFrame):
            # Either way: the assistant aggregator sends the context upstream to run the LLM again
            # (after a tool result, for example).
            await self._check_context_tools(frame.context)
            await self.push_frame(frame, direction)
            return

        hears_caller = self._check != "output"
        if hears_caller:
            # Either way: a context aggregator after this processor sends its speaking frames upstream too.
            await self._track_turn(frame)
            if self._voice:
                self._collect_voice(frame)
            if isinstance(frame, InputDTMFFrame) and self._asking is not None:
                await self._take_key(self._asking, str(frame.button.value))
                return  # it can be part of a code

        if direction != FrameDirection.DOWNSTREAM:
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, _STARTS_LLM_RUN):
            await self._check_downstream_context_tools()

        if isinstance(frame, InterruptionFrame):
            self._held.clear()
            self._text.clear()
            self._holding = False
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, LLMSetToolsFrame):
            self._emptied = None
            frame.tools = await self._offered(frame.tools)
            await self.push_frame(frame, direction)
            return

        if hears_caller:
            if _EAGER_TRANSCRIPTION is not None and isinstance(frame, _EAGER_TRANSCRIPTION):
                return  # never checked, so never passed on: the committed transcript follows
            if self._asking is not None and isinstance(frame, (InterimTranscriptionFrame, TranslationFrame)):
                return  # it can be part of the answer
            if isinstance(frame, TranscriptionFrame):
                await self._handle_transcription(frame)
                return

        if self._check in ("output", "both"):
            if isinstance(frame, LLMFullResponseStartFrame):
                self._holding = True
                self._held = [frame]
                self._text = []
                return
            if self._holding and isinstance(frame, LLMTextFrame):
                self._held.append(frame)
                self._text.append(frame.text)
                return
            if self._holding and isinstance(frame, LLMFullResponseEndFrame):
                self._held.append(frame)
                await self._release_output()
                return
            if self._holding and isinstance(frame, (EndFrame, CancelFrame)):
                await self._release_output()

        await self.push_frame(frame, direction)

    # -- the tools the LLM is offered --------------------------------------------

    async def _offered(self, tools: Any) -> Any:
        """The tools the LLM may have, in the format they came in. A list that can't be checked offers none."""
        before = getattr(tools, "_autessa_before", None)
        if before is not None and before[1] == [id(t) for t in tools.standard_tools]:
            tools = before[0]  # with the ones that were withheld last time: the settings may have changed
        definitions = tool_definitions_from(tools, server=self._tool_server)
        if not definitions:
            return tools
        try:
            kept = {id(d) for d in await self._fw.tools_to_offer(self.session_id, definitions, **self._about())}
        except Exception as err:  # noqa: BLE001 - whatever went wrong, the list wasn't cleared
            passes = await self._report_failure("TOOL_DEFINITIONS", err)
            kept = {id(d) for d in definitions} if passes else set()
        withheld = {d["name"] for d in definitions if id(d) not in kept}
        if withheld and withheld != self.withheld_tools:
            await self.push_error(f"Autessa firewall withheld tools: {', '.join(sorted(withheld))}.")
        self.withheld_tools = withheld
        if not withheld:
            return tools
        if not kept:
            self._emptied = tools
            return _no_tools(tools)
        offered = without_tools(tools, withheld)
        if hasattr(offered, "standard_tools"):
            offered._autessa_before = (tools, [id(t) for t in offered.standard_tools])
        return offered

    async def _check_context_tools(self, context: Any) -> None:
        """Check the tools on an LLM context, and take the withheld ones off it."""
        tools = getattr(context, "tools", None)
        if not _given(tools):
            if self._emptied is None:
                return
            tools = self._emptied
        self._emptied = None
        offered = await self._offered(tools)
        if offered is not getattr(context, "tools", None):
            self._set_context_tools(context, offered)

    def _downstream_aggregator(self) -> LLMUserAggregator | None:
        """The user context aggregator after this processor, if there is one."""
        processor = self.next
        for _ in range(_CONTEXT_SEARCH_LIMIT):
            if processor is None or isinstance(processor, LLMUserAggregator):
                return processor
            processor = processor.next
        return None

    def _watch_empty_turns(self) -> None:
        """Keep that aggregator from answering a turn as if it wasn't recognized when its words were kept back here."""
        params = getattr(self._downstream_aggregator(), "_params", None)
        config = getattr(params, "empty_user_turn", None)
        if self._check == "output" or config is None:  # None: turned off, or a Pipecat that never does it
            return
        if isinstance(config, _EmptyUserTurns):
            config = config.config
        own = copy.copy(params)  # the app may use its params for other calls too
        own.empty_user_turn = _EmptyUserTurns(config, lambda: self._kept_back)
        self._downstream_aggregator()._params = own  # type: ignore[union-attr]

    def _downstream_context(self) -> LLMContext | None:
        """The context of the user context aggregator after this processor, if there is one.

        Only the user aggregator sends its context on down to the LLM. (The
        assistant aggregator sends it upstream, where it passes the output
        processor as an ``LLMContextFrame``.)
        """
        context = getattr(self._downstream_aggregator(), "context", None)
        return context if isinstance(context, LLMContext) else None

    async def _check_downstream_context_tools(self) -> None:
        """Check the tools the LLM will be offered by the context aggregator after this processor.

        In the usual layout (this processor, then the user context aggregator,
        then the LLM) the context never passes this processor, so its tools are
        checked here: at start, and before each frame that can make the
        aggregator run the LLM.
        """
        context = self._downstream_context()
        if context is not None:
            await self._check_context_tools(context)

    @staticmethod
    def _set_context_tools(context: Any, tools: Any) -> None:
        setter = getattr(context, "set_tools", None)
        if callable(setter):
            setter(tools)
        else:
            try:
                context.tools = tools
            except AttributeError:
                logger.warning("Could not withhold tools on this context type.")

    # -- the caller's turns ------------------------------------------------------

    async def _track_turn(self, frame: Frame) -> None:
        """Follow whether the caller is speaking, to tell when their turn ends while a question waits."""
        if isinstance(frame, UserStartedSpeakingFrame):
            self._kept_back = False  # a new turn
            self._turn_over.clear()
        elif isinstance(frame, (UserStoppedSpeakingFrame, EndFrame, CancelFrame)):
            self._turn_over.set()
        if isinstance(frame, (VADUserStartedSpeakingFrame, UserStartedSpeakingFrame)):
            self._caller_speaking = True
            await self._stop_answer_timer()
        elif isinstance(frame, (VADUserStoppedSpeakingFrame, UserStoppedSpeakingFrame)):
            self._caller_speaking = False
            await self._start_answer_timer()
        elif isinstance(frame, (EndFrame, CancelFrame)):
            await self._stop_answer_timer()
            self._nobody_waits(self._asking)

    async def _start_answer_timer(self, *, after_key: bool = False) -> None:
        """(Re)start the wait for the end of an answer, while one is awaited and the caller is quiet."""
        await self._stop_answer_timer()
        asking = self._asking
        if asking is None:
            return
        if asking.typing:
            if asking.keys or after_key:
                self._answer_timer = self._run(self._answer_wait(KEYPAD_PAUSE), "answer_wait")
        elif not self._caller_speaking and (asking.parts or asking.left):
            wait = ANSWER_WAIT if asking.parts else LATE_WORDS
            self._answer_timer = self._run(self._answer_wait(wait), "answer_wait")

    async def _stop_answer_timer(self) -> None:
        timer, self._answer_timer = self._answer_timer, None
        if timer is not None:
            await self.cancel_task(timer)

    async def _answer_wait(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
        self._answer_timer = None  # from here on, new speech doesn't cancel what follows
        asking = self._asking
        if asking is None:
            return
        parts, asking.parts = asking.parts, []
        if asking.typing:
            await self._keys_done(asking)
        elif parts:
            await self._answered(asking, VerifyAnswer(" ".join(parts), spoken=True))
        elif asking.question is None:
            self._stop_asking(asking)  # the tool call is gone, and so are the words that were still to come

    async def _close_turn(self, frame: TranscriptionFrame) -> None:
        """Let the context aggregator end the caller's turn when ``frame`` is not passed on.

        Its turn strategies wait for a transcript, and without one the turn stays open for seconds. A blank one
        is enough for them, and never reaches the LLM's context.
        """
        if not self._turn_over.is_set() and self._downstream_aggregator() is not None:
            await self.push_frame(dataclasses.replace(frame, text=" ", result=None))

    async def _wait_for_turn_end(self) -> None:
        """Wait until a turn whose words were kept back has ended.

        Pipecat runs the LLM on a tool's result that arrives during a caller's turn as part of answering that
        turn. A turn kept back here is never answered, so the caller would not hear about the result.
        """
        if self._kept_back:
            try:
                await asyncio.wait_for(self._turn_over.wait(), RESULT_WAIT)
            except TimeoutError:
                logger.debug(f"{self}: the caller's turn is still open")

    async def _handle_transcription(self, frame: TranscriptionFrame) -> None:
        asking, before = self._asking, self._kept_back
        self._kept_back = before or bool(frame.text.strip())
        if asking is not None or self._is_last_code(frame.text):
            if asking is not None and not asking.typing:
                asking.parts.append(frame.text)  # never passed on; it is the answer once the turn ends
                await self._start_answer_timer()
            await self._close_turn(frame)
            return
        _, d = await self._check_step("USER_INPUT", text=frame.text)
        if d.proceed:
            self._kept_back = before
            await self.push_frame(frame)
            return
        await self._close_turn(frame)
        await self._note(d.tombstone)
        if not self._drop_blocked:
            await self._say(d.reply)

    async def _note(self, text: str | None, *, run_llm: bool = False) -> None:
        """Put a note in the LLM's context where the caller's words would have been."""
        if text and self._downstream_context() is not None:
            if run_llm:
                await self._check_downstream_context_tools()
            note: Any = {"role": "user", "content": text}
            await self.push_frame(LLMMessagesAppendFrame(messages=[note], run_llm=run_llm))

    # -- verification ------------------------------------------------------------

    async def _ask_caller(self, asking: _Asking, question: VerifyQuestion) -> VerifyAnswer:
        """Ask the caller, and wait for their next turn or the keypad. The firewall client calls it."""
        answer: asyncio.Future[VerifyAnswer] = asyncio.get_running_loop().create_future()
        await self._stop_answer_timer()
        asking.question, asking.answer = question, answer
        asking.parts, asking.keys, asking.typing, asking.left = [], "", False, False
        self._asking = asking
        await self._say(self._question_text(question))
        return await answer

    async def _answered(self, asking: _Asking, answer: VerifyAnswer) -> None:
        question, asking.question = asking.question, None
        asking.keys = ""
        if asking.left:
            self._stop_asking(asking)
            await self._answer_without_call(question, answer)
        elif question is not None and asking.answer is not None and not asking.answer.done():
            asking.answer.set_result(answer)

    async def _answer_without_call(self, question: VerifyQuestion | None, answer: VerifyAnswer) -> None:
        """The answer to a question whose tool call was cancelled, as Pipecat does when the caller speaks.

        It still goes to the firewall, and only there. The model is told that they answered, not whether they passed,
        and can make the same call again: that call is checked from the start.
        """
        note = _ANSWERED
        if is_never_mind(answer.answer):
            note = _DECLINED
        elif question is not None:
            try:
                await self._fw.handle_challenge(question.challenge_id, answer.answer, spoken=bool(answer.spoken))
            except Exception as err:  # noqa: BLE001 - not verified, whatever went wrong
                # Only the kind of error: its text and traceback could hold the answer.
                kind = f"{type(err).__name__} {getattr(err, 'code', '')}".rstrip()
                await self.push_error(f"Autessa verification failed: {kind}")
        await self._wait_for_turn_end()
        await self._note(note, run_llm=True)

    def _stop_asking(self, asking: _Asking) -> None:
        """From now on, what the caller says is a message again."""
        if self._asking is not asking:
            return
        self._asking = None
        if self._leave_timer is not None:
            self._leave_timer.cancel()
            self._leave_timer = None

    async def _done_asking(self, asking: _Asking) -> None:
        """The question is settled. When the caller is still speaking or typing, the rest of it isn't passed on."""
        if self._asking is not asking or asking.left:
            return
        asking.question = None
        if self._caller_speaking or asking.parts or asking.keys:
            asking.left = True
            await self._start_answer_timer()
        else:
            self._stop_asking(asking)

    async def _call_is_gone(self, asking: _Asking) -> None:
        """The tool call was cancelled while its question waited. The answer can still come."""
        if self._asking is not asking:
            return
        asking.left = True
        if asking.question is not None:
            wait = _seconds_left(asking.question)
            self._leave_timer = asyncio.get_running_loop().call_later(wait, self._stop_asking, asking)
        else:
            await self._start_answer_timer()

    @staticmethod
    def _nobody_waits(asking: _Asking | None) -> None:
        if asking is not None and asking.answer is not None and not asking.answer.done():
            asking.answer.set_exception(RuntimeError("the call ended before the caller answered"))
            asking.answer.exception()  # nobody may be left to read it

    # -- the keypad

    async def _take_key(self, asking: _Asking, key: str) -> None:
        if asking.question is None:
            return  # between two questions
        asking.typing = True
        asking.parts = []
        if key == "*":
            asking.keys = ""
        elif key == "#":
            await self._stop_answer_timer()
            await self._keys_done(asking)
            return
        elif key in "0123456789":
            asking.keys += key
            if asking.question.methods == ["AUTHENTICATOR_CODE"] and len(asking.keys) == 6:
                await self._stop_answer_timer()
                await self._keys_done(asking)
                return
        await self._start_answer_timer(after_key=True)

    async def _keys_done(self, asking: _Asking) -> None:
        keys, asking.keys = asking.keys, ""
        if keys:
            self._last_code = keys, asyncio.get_running_loop().time() + KEYPAD_ECHO
            await self._answered(asking, VerifyAnswer(keys, spoken=False))
        else:
            asking.typing = False  # nothing was entered: they may as well say it

    def _is_last_code(self, text: str) -> bool:
        """Whether a transcript is the code from the keypad, as Pipecat's ``DTMFAggregator`` sends it."""
        code, until = self._last_code
        if not code:
            return False
        if asyncio.get_running_loop().time() > until:
            self._last_code = "", 0.0
            return False
        return code in "".join(c for c in text if c.isdigit())

    # -- the bot's reply -----------------------------------------------------------

    async def _release_output(self) -> None:
        held, text = self._held, "".join(self._text)
        self._held, self._text, self._holding = [], [], False
        if text.strip():
            result, d = await self._check_step("FINAL_RESPONSE", text=text)
            if not d.proceed:
                silent = self._drop_blocked and result.action != "REDACT"
                instead = [] if silent else [LLMTextFrame(d.reply or self._blocked_message)]
                end = [f for f in held[1:] if isinstance(f, LLMFullResponseEndFrame)]
                held = [held[0], *instead, *end]
        for f in held:
            await self.push_frame(f)

    # -- voice -------------------------------------------------------------------

    def _collect_voice(self, frame: Frame) -> None:
        """Collect the user's audio per turn, and check it in the background when the turn ends."""
        if isinstance(frame, UserStartedSpeakingFrame):
            self._user_speaking = True
            self._audio = bytearray()
        elif isinstance(frame, InputAudioRawFrame) and self._user_speaking:
            self._audio.extend(frame.audio)
            self._audio_rate = frame.sample_rate
            self._audio_channels = frame.num_channels
        elif isinstance(frame, UserStoppedSpeakingFrame):
            self._user_speaking = False
            audio, self._audio = bytes(self._audio), bytearray()
            if audio:
                self._run(self._check_voice(audio, self._audio_rate, self._audio_channels), "check_voice")

    async def _check_voice(self, pcm: bytes, rate: int, channels: int) -> None:
        # Nothing to stop here: the firewall keeps the result for the next protected tool.
        if rate == 16000 and channels == 1:
            await self._check_step("VOICE", audio_b64=pcm, audio_format="pcm16_16k")
        else:
            await self._check_step("VOICE", audio_b64=_wav(pcm, rate, channels), audio_format="wav")

    # -- tool calls ----------------------------------------------------------

    def protect_tool(
        self,
        handler: ToolHandler | None = None,
        *,
        tool_type: str | None = None,
        tool_gated: bool | None = None,
        tool_disclosure: Mapping[str, Any] | None = None,
    ) -> Any:
        """Wrap a Pipecat function handler so the firewall checks each call and its result.

        Use it where you register the handler, or as a decorator::

            llm.register_function("send_payment", check_user.protect_tool(send_payment, tool_gated=True))

            @check_user.protect_tool(tool_gated=True)
            async def send_payment(params: FunctionCallParams): ...

        ``handler`` is what you pass to ``llm.register_function``: an async
        function that takes ``FunctionCallParams``. Around it:

        1. The call is checked as ``TOOL_CALL``. When it is stopped, the
           handler doesn't run and the model gets the firewall's short text as
           the tool's result.
        2. When something has to be taken out of the arguments, the handler
           gets them without it, in ``params.arguments``. The LLM's context
           and Pipecat's frames then have the call that way too.
        3. When the caller must verify, the bot asks and the call waits. The
           answer goes only to the firewall. After it, the call is checked
           again and only that check counts.
        4. Each result the handler sends to ``params.result_callback`` is
           checked as ``TOOL_RESULT``. The model gets the firewall's text
           instead of a stopped one. A result can wait until the caller has
           verified: it is kept in memory, and the same call made again gets
           it without running the handler a second time.

        Verification needs this processor to hear the person, so wrap with
        the ``check="input"`` (or ``"both"``) processor. The answer is a new
        turn, and Pipecat cancels a tool call when the user starts speaking:
        register a tool that may ask to verify with
        ``cancel_on_interruption=False`` so it waits. A call cancelled while
        it waits never runs. The answer still goes only to the firewall, and
        the model is told that it can make the same call again.

        The settings below can only add protection: the agent's config comes
        first.

        Args:
            handler: The function handler. Leave it out to use the settings
                with a decorator.
            tool_type: The kind of tool, for example ``SEND_EMAIL``.
            tool_gated: True when the tool needs a verified person.
            tool_disclosure: ``{"sensitive": True}`` when the tool returns
                sensitive records.
        """
        if handler is None:
            return functools.partial(
                self.protect_tool, tool_type=tool_type, tool_gated=tool_gated, tool_disclosure=tool_disclosure
            )
        if getattr(handler, "_autessa_protected", False):
            return handler
        if not callable(handler):
            raise TypeError("protect_tool needs the function handler you pass to register_function.")
        settings: dict[str, Any] = {
            "tool_type": tool_type, "tool_gated": tool_gated, "tool_disclosure": tool_disclosure
        }

        @functools.wraps(handler)
        async def protected(params: Any) -> None:
            name = str(getattr(params, "function_name", None) or getattr(handler, "__name__", "tool"))
            server = self._tool_server.get(name) if isinstance(self._tool_server, Mapping) else self._tool_server
            about = {**self._about(), **{k: v for k, v in {"tool_server": server, **settings}.items() if v is not None}}
            await _ToolCall(self, handler, params, name, about).run()

        protected._autessa_protected = True  # type: ignore[attr-defined]
        return protected

    async def cleanup(self) -> None:
        for task in list(self._tasks):
            await self.cancel_task(task)
        self._answer_timer = None
        asking = self._asking
        if asking is not None:
            self._nobody_waits(asking)  # no answer: a tool call that waits is stopped
            self._stop_asking(asking)
        await super().cleanup()
        if self._owns_firewall:
            await self._fw.aclose()


class _ToolCall:
    """One call of a protected handler."""

    def __init__(
        self, processor: AutessaFirewallProcessor, handler: ToolHandler, params: Any, name: str, about: Any
    ) -> None:
        self._processor = processor
        self._handler = handler
        self._params = params
        self._name = name
        self._about: CheckOptions = about
        self._asked_for: dict[str, Any] = _jsonable(dict(getattr(params, "arguments", None) or {}))
        self._args = self._asked_for
        self._asking = _Asking()
        self._last: tuple[str, InspectResult] | None = None
        self._result: asyncio.Future[tuple[Any, Any]] = asyncio.get_running_loop().create_future()
        self._given = asyncio.Event()  # the model has the result
        self._over = False
        self._task: asyncio.Task[None] | None = None

    async def run(self) -> None:
        processor = self._processor
        ask = processor._ask
        if ask is None and processor._check != "output":
            ask = functools.partial(processor._ask_caller, self._asking)
        try:
            done = await processor._fw.run_tool(
                processor.session_id,
                self._name,
                self._asked_for,
                self._run_handler,
                ask=ask,
                fail_open=processor._fail_open,
                on_verdict=self._seen,
                **self._about,
            )
            await processor._done_asking(self._asking)
            self._keep(done.args)
            await self._report(done)
            given = done.result._original if isinstance(done.result, _Output) else done.result
            _, properties = self._result.result() if self._result.done() else (None, None)
            await processor._wait_for_turn_end()
            await self._give(given if done.ok else done.text, properties)
            self._over = True
            self._given.set()
            if self._task is not None:
                await self._task  # what the handler still does after giving its result
        except _NoResult:
            await processor._done_asking(self._asking)
        except asyncio.CancelledError:
            await processor._call_is_gone(self._asking)
            raise
        finally:
            self._over = True
            if self._task is not None and not self._task.done():
                self._task.cancel()
                await asyncio.wait({self._task})

    async def _seen(self, result: InspectResult, phase: str) -> None:
        self._last = phase, result
        await self._processor._call_event_handler("on_result", phase, result)

    async def _report(self, done: ToolRun) -> None:
        processor = self._processor
        if done.error is not None:
            await processor._report_failure("TOOL_RESULT" if done.ran else "TOOL_CALL", done.error)
        elif not done.ok and self._last is not None:
            await processor._call_event_handler("on_blocked", *self._last)
        original = done.result._original if isinstance(done.result, _Output) else done.result
        await processor._call_event_handler("on_tool_run", self._name, dataclasses.replace(done, result=original))

    async def _run_handler(self, allowed: dict[str, Any]) -> _Output:
        await self._processor._done_asking(self._asking)
        self._keep(allowed)
        params = self._with(arguments=allowed, result_callback=self._take_result)
        self._task = asyncio.ensure_future(self._handler(params))
        either: set[asyncio.Future[Any]] = {self._task, self._result}
        await asyncio.wait(either, return_when=asyncio.FIRST_COMPLETED)
        if self._result.done():
            return _output(self._result.result()[0])
        self._task.result()  # raises what the handler raised
        raise _NoResult

    def _with(self, **changes: Any) -> Any:
        """A copy of Pipecat's ``FunctionCallParams`` with some of it changed."""
        if dataclasses.is_dataclass(self._params) and not isinstance(self._params, type):
            return dataclasses.replace(self._params, **changes)
        params = copy.copy(self._params)
        for name, value in changes.items():
            setattr(params, name, value)
        return params

    def _keep(self, used: dict[str, Any]) -> None:
        """Put changed arguments everywhere Pipecat keeps the call, so what was taken out is gone from there."""
        self._args = used
        if _same(used, self._asked_for):
            return
        shared = self._params.arguments
        if isinstance(shared, dict):  # Pipecat's own frames about this call have the same object
            shared.clear()
            shared.update(copy.deepcopy(used))
        for message in getattr(getattr(self._params, "context", None), "messages", None) or []:
            for call in (message.get("tool_calls") or []) if isinstance(message, dict) else []:
                if call.get("id") == self._params.tool_call_id:
                    call["function"]["arguments"] = json.dumps(used, ensure_ascii=False)

    async def _give(self, result: Any, properties: Any) -> None:
        if properties is None:
            await self._params.result_callback(result)
        else:
            await self._params.result_callback(result, properties=properties)

    async def _take_result(self, result: Any, *, properties: Any = None) -> None:
        """The ``result_callback`` the handler gets."""
        final = getattr(properties, "is_final", True)
        if final and not self._over:
            if self._result.done():
                return  # Pipecat takes one result for a call
            self._result.set_result((result, properties))
            await self._given.wait()
            return
        # A report on the way, or a result after the handler has ended.
        checked = await self._check_now(result, keep=final)
        await self._processor._wait_for_turn_end()
        await self._give(checked, properties)

    async def _check_now(self, result: Any, *, keep: bool) -> Any:
        """What the model gets for a result that comes outside of the call itself. Nobody is asked for it."""
        processor, output = self._processor, _output(result)
        fw, args = processor._fw, copy.deepcopy(self._args)

        async def check() -> InspectResult:
            verdict = await fw.check_tool_result(processor.session_id, self._name, output, args=args, **self._about)
            await self._seen(verdict, "TOOL_RESULT")
            return verdict

        try:
            checked = await fw.check_with_verification(check)
        except Exception as err:  # noqa: BLE001 - whatever went wrong, the result wasn't cleared
            if await processor._report_failure("TOOL_RESULT", err):
                return result
            waits, text, not_kept = True, UNCHECKED_RESULT, UNCHECKED_RESULT
        else:
            if checked.decision.proceed:
                return result
            await processor._call_event_handler("on_blocked", "TOOL_RESULT", checked.verdict)
            cant = checked.verdict.cant_verify
            waits = checked.verdict.action == "VERIFY_FIRST" and (
                cant is None or cant.code not in ("NO_SUBJECT", "NO_METHOD")
            )
            text, not_kept = checked.decision.tool_result or UNCHECKED_RESULT, RESULT_NOT_KEPT
        if keep and waits:
            call = WaitingCall(
                conversation_id=processor.session_id, tool_name=self._name, args=args,
                subject_id=self._about.get("subject_id"), firewall_id=processor.firewall_id,
                tool_server=self._about.get("tool_server"),
            )
            if not fw.waiting.keep(call, output):
                return not_kept
        return text
