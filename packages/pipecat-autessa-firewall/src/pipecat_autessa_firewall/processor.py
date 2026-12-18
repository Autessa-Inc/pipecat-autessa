# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Autessa AI Application Firewall as a Pipecat frame processor."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import functools
import hashlib
import io
import json
import uuid
import wave
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from loguru import logger
from pipecat.frames import frames as _frames
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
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

from autessa.core import AutessaError
from autessa.firewall import (
    DEFAULT_SAFE_REPLY,
    AsyncFirewall,
    Decision,
    InspectResult,
    check_conversation_id,
    decide,
    fail_mode_applies,
    is_signed_session_id,
    withheld_tool_names,
)

__all__ = ["AutessaFirewallProcessor", "tool_definitions_from", "without_tools"]

Check = Literal["input", "output", "both"]
ToolHandler = Callable[[Any], Awaitable[None]]

DEFAULT_VERIFIED_MESSAGE = "Thanks, you're verified."
DEFAULT_CHALLENGE_PROMPT = "Before I go on, I need to verify you."
#: What the model gets for a stopped tool call or result when the decision carries no text of its own.
_STOPPED_TOOL = {
    phase: decide({"action": "BLOCK"}, phase=phase).tool_result or "" for phase in ("TOOL_CALL", "TOOL_RESULT")
}
#: Seconds of quiet (no new final transcript, and the caller not speaking) that end the caller's turn
#: while a challenge waits. Speech to text can send one answer as several final pieces; every piece
#: until then is part of the same answer, which is verified once.
ANSWER_WAIT = 1.0
#: The longest a tool's result waits for the caller's turn to end, when that turn's words are not passed on.
RESULT_WAIT = 8.0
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


def tool_definitions_from(tools: Any, *, server: str | None = None) -> list[dict[str, Any]]:
    """Turn Pipecat tools into firewall tool definitions ``{name, description, inputSchema}``.

    Accepts a ``ToolsSchema``, a list of ``FunctionSchema`` objects, direct
    functions, or plain dicts (``{"name", "description", "parameters"}``, a
    ``{"type": "function", "function": {...}}`` wrapper, or ``input_schema``).
    """
    if tools is None or type(tools).__name__ == "NotGiven":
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
        if server:
            d["server"] = server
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

    Works for a ``ToolsSchema`` (its standard tools), a list of tools, or a
    single tool (which becomes an empty list when it is withheld).
    """
    if not names or tools is None or type(tools).__name__ == "NotGiven":
        return tools
    if hasattr(tools, "standard_tools"):
        kept = [t for t in (tools.standard_tools or []) if _tool_name(t) not in names]
        try:
            return type(tools)(standard_tools=kept, custom_tools=getattr(tools, "custom_tools", None))
        except TypeError:
            tools.standard_tools = kept
            return tools
    if isinstance(tools, Mapping):
        return [] if _tool_name(tools) in names else tools
    if isinstance(tools, Iterable) and not isinstance(tools, (str, bytes)):
        return [t for t in tools if _tool_name(t) not in names]
    return [] if _tool_name(tools) in names else tools


def _fingerprint(defs: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(defs, sort_keys=True, default=str).encode()).hexdigest()


def _redacted(result: InspectResult) -> str | None:
    """The checked text with personal data masked, to use in place of the original.

    None when the server masked nothing, and in monitor mode (``enforced`` False),
    where nothing is changed.
    """
    if result.enforced is False:
        return None
    return result.redacted_text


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


def _with_result_callback(params: Any, result_callback: Any) -> Any:
    """A copy of Pipecat's ``FunctionCallParams`` with another ``result_callback``."""
    if dataclasses.is_dataclass(params) and not isinstance(params, type):
        return dataclasses.replace(params, result_callback=result_callback)
    params = copy.copy(params)
    params.result_callback = result_callback
    return params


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
class _Question:
    """A verification question the bot asked. The caller's next turn is the answer."""

    result: InspectResult
    passed: asyncio.Future[bool]
    message: dict[str, Any] | None = None  # the held message, when it is a message that waits
    verifying: bool = False


class AutessaFirewallProcessor(FrameProcessor):
    """Checks a Pipecat conversation with the Autessa firewall, and does what the firewall's answer says.

    Put one instance after speech-to-text to check what the user says
    (``check="input"``), and one after the LLM to check what the bot says
    (``check="output"``). Give both the same ``session_id``.

    What it does:

    * **User input:** each final ``TranscriptionFrame`` is checked as
      ``USER_INPUT`` before it reaches the LLM. A stopped message is dropped,
      the LLM's context gets a short note in its place, and the bot says the
      policy's reply. When the firewall masked personal data in a message
      (``redacted_text``), the masked text goes on instead. An
      ``EagerTranscriptionFrame`` is dropped, so nothing reaches the LLM
      before its committed transcript is checked.
    * **Verification:** when the firewall asks who the caller is (at a message
      or a protected tool call), the bot asks the question and the step waits.
      The caller's next turn is the answer: every piece of it, until they have
      been quiet for :data:`ANSWER_WAIT` seconds. It goes only to the
      firewall. If it passes, the same step is checked again, once, and only
      the new answer counts. Otherwise the step is stopped. Needs a
      ``subject_id``, and a processor that hears the caller.
    * **Bot output:** the LLM's text for a turn is held until the turn ends,
      then checked as ``FINAL_RESPONSE``. A stopped reply is replaced with the
      policy's reply (or dropped with ``drop_blocked=True``), a masked one
      with the masked text.
    * **Voice** (``voice=True``): the user's audio for each turn is checked
      as ``VOICE`` for cloned or synthetic voices, in the background. It never
      stops the turn: the firewall applies it at the next protected tool.
    * **Tool definitions:** tools passed as ``tools=`` (checked at start),
      tools in an ``LLMSetToolsFrame`` and the tools on the LLM's context are
      checked as ``TOOL_DEFINITIONS`` when they change. The context's tools are
      checked wherever the context passes this processor (an
      ``LLMContextFrame``, either way), and, by a processor before the user
      context aggregator (the input processor in the usual layout), at start
      and before each frame that can make that aggregator run the LLM. The
      tools the firewall withholds are taken off the frame or the context; the
      rest go through. :attr:`withheld_tools` lists the names withheld so far.
    * **Tool calls** (opt-in, per handler): wrap a handler with
      :meth:`protect_tool` when you register it. Pipecat gives a frame
      processor no way to stop a tool call, so a handler you don't wrap is
      never stopped.

    In monitor mode (``enforced`` False in the result) nothing is stopped,
    masked or withheld: every check is recorded and the conversation goes on.

    Event handlers: ``on_result(processor, phase, result)`` for every check,
    and ``on_blocked(processor, phase, result)`` when a step is stopped and
    there is nothing left to wait for.

    Args:
        session_id: Your conversation id, at least 8 characters, different for
            each call. Give the input and output processors the same one. Left
            out, a random UUID is made for each conversation (at every
            ``StartFrame``). An id that can't stand for one conversation
            (``demo``, for example) raises a ``ValidationError``.
        check: ``input``, ``output`` or ``both`` (when one instance sees both).
        firewall: An ``AsyncFirewall`` to use, for example one with a
            ``session_secret``. Otherwise one is made from ``api_key`` (or
            ``AUTESSA_API_KEY``) and ``policy_name``.
        subject_id: Your stable id for the caller or user. Verification and
            approvals need it.
        blocked_message: What the bot says for a stopped message or reply when
            the firewall sends no reply of its own.
        verified_message: What the bot says when an answer passes, or None.
        drop_blocked: Say nothing for a stopped message or reply.
        voice: Also check the user's voice each turn.
        tools: Tools to check at start (any Pipecat tools format).
        tool_server: A name for where the tools come from (for example an MCP
            server). Sent with the definitions, and with protected tool calls.
        fail_open: Let a step through when Autessa can't be reached, times out
            or fails. False (the default) stops it. Any other error (a wrong
            key, a refused session, an answer that isn't a verdict) always
            stops the step. Either way an ``ErrorFrame`` goes upstream.
        timeout: Seconds to wait for each firewall check (default 3, so a slow
            check never leaves a caller in silence for long). A check that
            takes longer counts as one that timed out. ``None`` waits as long
            as the client does.
    """

    def __init__(
        self,
        *,
        session_id: str | None = None,
        check: Check = "both",
        firewall: AsyncFirewall | None = None,
        api_key: str | None = None,
        policy_name: str | None = None,
        subject_id: str | None = None,
        blocked_message: str = DEFAULT_SAFE_REPLY,
        verified_message: str | None = DEFAULT_VERIFIED_MESSAGE,
        drop_blocked: bool = False,
        voice: bool = False,
        tools: Any = None,
        tool_server: str | None = None,
        fail_open: bool = False,
        timeout: float | None = 3.0,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        if check not in ("input", "output", "both"):
            raise ValueError("check must be input, output or both.")
        if timeout is not None and timeout <= 0:
            raise ValueError("timeout must be more than 0, or None.")
        if session_id is not None and not is_signed_session_id(session_id):
            check_conversation_id(session_id)
        self._owns_firewall = firewall is None
        self._fw = firewall or AsyncFirewall(api_key, policy_name=policy_name)
        self._fixed_session = session_id
        self.session_id = session_id or str(uuid.uuid4())
        self.withheld_tools: set[str] = set()
        self._check = check
        self._subject_id = subject_id
        self._blocked_message = blocked_message
        self._verified_message = verified_message
        self._drop_blocked = drop_blocked
        self._voice = voice
        self._tools = tools
        self._tool_server = tool_server
        self._fail_open = fail_open
        self._timeout = timeout
        #: Tool sets already checked: the last one checked, and the same set without the tools it withheld.
        self._tools_fingerprints: set[str] = set()
        self._started = False
        self._tasks: set[asyncio.Task] = set()
        # output aggregation
        self._holding = False
        self._held: list[Frame] = []
        self._text: list[str] = []
        # verification
        self._question: _Question | None = None
        self._answer_parts: list[str] = []
        self._awaiting_answer = False  # the turn that was challenged has ended: the next turn is the answer
        self._answer_timer: asyncio.Task | None = None
        self._caller_speaking = False
        self._kept_back = False  # words of the caller's current turn are being checked, or were not passed on
        self._turn_over = asyncio.Event()  # cleared while the context aggregator has a caller's turn open
        self._turn_over.set()
        # voice state
        self._user_speaking = False
        self._audio = bytearray()
        self._audio_rate = 16000
        self._audio_channels = 1
        for event in ("on_result", "on_blocked"):
            self._register_event_handler(event)

    @property
    def firewall(self) -> AsyncFirewall:
        return self._fw

    # -- checks --------------------------------------------------------------

    async def _inspect(self, phase: str, *, again: bool = False, **fields: Any) -> InspectResult:
        """Ask the firewall about one step. A check that can't be made is a BLOCK, unless ``fail_open`` applies.

        ``again``: the second check, after the caller passed. Passing alone never runs a step, so ``fail_open``
        doesn't apply to it.
        """
        try:
            result = await asyncio.wait_for(
                self._fw.inspect(self.session_id, phase, subject_id=self._subject_id, **fields),  # type: ignore[arg-type]
                timeout=self._timeout,
            )
        except Exception as err:  # noqa: BLE001 - whatever went wrong, the step wasn't checked
            if isinstance(err, AutessaError) and err.code.startswith("CONVERSATION_ID_"):
                raise
            applies = fail_mode_applies(err) and not again
            why = f"no answer within {self._timeout} seconds" if isinstance(err, TimeoutError) else str(err)
            message = f"Autessa firewall check failed ({phase}): {why}"
            if self._fail_open and not applies:
                message += " fail_open doesn't apply here: the step was stopped."
            await self.push_error(message, exception=err)
            action = "ALLOW" if self._fail_open and applies else "BLOCK"
            result = InspectResult.model_validate({"action": action, "enforced": True, "reasons": ["FIREWALL_ERROR"]})
        await self._call_event_handler("on_result", phase, result)
        return result

    async def _check_step(
        self, phase: str, fields: dict[str, Any], *, can_verify: bool = False, can_approve: bool = False, again: bool = False
    ) -> tuple[InspectResult, Decision]:
        """Check one step. Returns the firewall's result and what to do about it.

        When the decision holds for ``VERIFY``, :meth:`_ask` the caller and go on with :meth:`_after_answer`.
        """
        result = await self._inspect(phase, again=again, **fields)
        # Asking needs a caller this processor hears, someone to verify, and a challenge to answer.
        can_verify = bool(
            can_verify
            and self._check != "output"
            and self._subject_id
            and result.challenge
            and result.challenge.challenge_id
        )
        return result, await self._decide(phase, result, can_verify=can_verify, can_approve=can_approve)

    async def _after_answer(
        self,
        question: _Question,
        phase: str,
        result: InspectResult,
        fields: dict[str, Any],
        *,
        can_approve: bool = False,
    ) -> tuple[InspectResult, Decision]:
        """Wait for the answer. A pass checks the same step again, once; anything else follows the first result."""
        if await asyncio.shield(question.passed):
            return await self._check_step(phase, fields, can_approve=can_approve, again=True)
        return result, await self._decide(phase, result, can_approve=can_approve)

    async def _decide(
        self, phase: str, result: InspectResult, *, can_verify: bool = False, can_approve: bool = False
    ) -> Decision:
        verdict = result if result.safe_reply else result.model_copy(update={"safe_reply": self._blocked_message})
        d = decide(verdict, phase=phase, can_verify=can_verify, can_approve=can_approve)
        if d.hold is None and (not d.proceed or d.withheld_tools):
            await self._call_event_handler("on_blocked", phase, result)
        return d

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
            self._tools_fingerprints = set()
            self._kept_back = False
            self._turn_over.set()
            self._watch_empty_turns()
            await self.push_frame(frame, direction)
            if self._tools is not None:
                await self._check_tools(self._tools)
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
            withheld = await self._check_tools(frame.tools)
            if withheld:
                frame.tools = without_tools(frame.tools, withheld)
            await self.push_frame(frame, direction)
            return

        if hears_caller:
            if _EAGER_TRANSCRIPTION is not None and isinstance(frame, _EAGER_TRANSCRIPTION):
                return  # never checked, so never passed on: the committed transcript follows
            if self._question is not None and isinstance(frame, (InterimTranscriptionFrame, TranslationFrame)):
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

    async def _check_tools(self, tools: Any) -> set[str]:
        """Check tool definitions; return the names to withhold (empty in monitor mode)."""
        defs = tool_definitions_from(tools, server=self._tool_server)
        if not defs:
            return set()
        fp = _fingerprint(defs)
        if fp in self._tools_fingerprints:
            return set(self.withheld_tools & {d["name"] for d in defs})
        result, _ = await self._check_step("TOOL_DEFINITIONS", {"tools": defs})
        withheld = withheld_tool_names(result, defs)
        if withheld:
            reasons = ", ".join(result.finding_kinds or result.reasons or []) or "policy"
            names = ", ".join(sorted(withheld))
            await self.push_error(f"Autessa firewall withheld tools: {names} ({reasons}).")
        self.withheld_tools = withheld
        # What goes on is this set without the withheld tools, which was checked as part of this one.
        self._tools_fingerprints = {fp, _fingerprint([d for d in defs if d["name"] not in withheld])}
        return withheld

    async def _check_context_tools(self, context: Any) -> None:
        """Check the tools on an LLM context, and take the withheld ones off it."""
        tools = getattr(context, "tools", None)
        if tools is None:
            return
        withheld = await self._check_tools(tools)
        if withheld:
            self._set_context_tools(context, without_tools(tools, withheld))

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
            self._answer_parts = []

    async def _start_answer_timer(self) -> None:
        """(Re)start the wait for the caller's turn to end, while a question waits and they are quiet."""
        await self._stop_answer_timer()
        if self._question is not None and not self._caller_speaking:
            self._answer_timer = self._run(self._answer_wait(), "answer_wait")

    async def _stop_answer_timer(self) -> None:
        timer, self._answer_timer = self._answer_timer, None
        if timer is not None:
            await self.cancel_task(timer)

    async def _answer_wait(self) -> None:
        await asyncio.sleep(ANSWER_WAIT)
        self._answer_timer = None  # from here on, new speech doesn't cancel the verify below
        question = self._question
        if question is None or question.verifying:
            return
        if not self._awaiting_answer:
            self._awaiting_answer = True  # the challenged turn is over; the next turn is the answer
            return
        parts, self._answer_parts = self._answer_parts, []
        if parts:
            await self._verify_answer(question, " ".join(parts))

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
        question, before = self._question, self._kept_back
        self._kept_back = before or bool(frame.text.strip())
        if question is not None:
            if self._awaiting_answer:
                self._answer_parts.append(frame.text)  # never passed on; verified when the turn ends
            elif question.message is not None:
                question.message["text"] += f" {frame.text}"  # the rest of the held message; checked with it
            await self._close_turn(frame)
            await self._start_answer_timer()
            return
        fields = {"text": frame.text}
        result, d = await self._check_step("USER_INPUT", fields, can_verify=True)
        if d.hold is None:
            if d.proceed:
                self._kept_back = before
            else:
                await self._close_turn(frame)
            await self._finish_message(frame, fields, result, d)
            return
        question = await self._ask(result, message=fields)
        await self._close_turn(frame)

        async def finish() -> None:
            final, decision = await self._after_answer(question, "USER_INPUT", result, fields)
            await self._finish_message(frame, fields, final, decision)

        self._run(finish(), "held_message")  # not awaited: the answer comes through this processor too

    async def _finish_message(
        self, frame: TranscriptionFrame, fields: dict[str, Any], result: InspectResult, d: Decision
    ) -> None:
        if d.proceed:
            frame.text = _redacted(result) or fields["text"]
            await self.push_frame(frame)
            return
        if d.tombstone and self._downstream_context() is not None:
            note: Any = {"role": "user", "content": d.tombstone}
            await self.push_frame(LLMMessagesAppendFrame(messages=[note], run_llm=False))
        if not self._drop_blocked:
            await self._say(d.reply)

    # -- verification ------------------------------------------------------------

    async def _ask(self, result: InspectResult, message: dict[str, Any] | None = None) -> _Question:
        """Ask the caller to verify. When a question is waiting already, its answer counts for this step too."""
        question = self._question
        if question is None:
            question = _Question(result, asyncio.get_running_loop().create_future(), message)
            self._question = question
            self._answer_parts = []
            self._awaiting_answer = message is None  # more pieces of the held message's own turn can still come
            await self._say((result.challenge.prompt if result.challenge else None) or DEFAULT_CHALLENGE_PROMPT)
            await self._start_answer_timer()
        return question

    async def _verify_answer(self, question: _Question, answer: str) -> None:
        """Send the caller's whole answer to the firewall, and nowhere else."""
        question.verifying = True
        try:
            outcome = await asyncio.wait_for(
                self._fw.handle_challenge(question.result, answer, spoken=True), timeout=self._timeout
            )
            passed, pending = outcome.passed, outcome.pending
        except Exception as err:  # noqa: BLE001 - not verified, whatever went wrong
            passed = pending = False
            # Only the kind of error: its text and traceback could hold the answer.
            kind = f"{type(err).__name__} {getattr(err, 'code', '')}".rstrip()
            await self.push_error(f"Autessa challenge check failed: {kind}")
        question.verifying = False
        if pending:
            return
        self._question, self._answer_parts, self._awaiting_answer = None, [], False
        if passed:
            await self._say(self._verified_message)
        if not question.passed.done():
            question.passed.set_result(passed)

    # -- the bot's reply -----------------------------------------------------------

    async def _release_output(self) -> None:
        held, text = self._held, "".join(self._text)
        self._held, self._text, self._holding = [], [], False
        if not text.strip():
            for f in held:
                await self.push_frame(f)
            return
        result, d = await self._check_step("FINAL_RESPONSE", {"text": text})
        instead = _redacted(result) if d.proceed else d.reply or self._blocked_message
        if instead is not None:
            if not d.proceed and self._drop_blocked:
                instead = ""
            end = [f for f in held[1:] if isinstance(f, LLMFullResponseEndFrame)]
            held = [held[0], *([LLMTextFrame(instead)] if instead else []), *end]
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
            await self._inspect("VOICE", audio_b64=pcm, audio_format="pcm16_16k")
        else:
            await self._inspect("VOICE", audio_b64=_wav(pcm, rate, channels), audio_format="wav")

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
        2. When an admin must approve the call, that text says so. The same
           call runs once it is approved and the model makes it again in this
           conversation.
        3. When the caller must verify, the bot asks and the call waits. The
           answer goes only to the firewall. If it passes, the call is checked
           again and only the new answer counts.
        4. Each result the handler sends to ``params.result_callback`` is
           checked as ``TOOL_RESULT``. The model gets the firewall's text
           instead of a stopped one, and the masked text when there is one.

        Verification needs this processor to hear the person, so wrap with
        the ``check="input"`` (or ``"both"``) processor. The answer is a new
        turn, and Pipecat cancels a tool call when the user starts speaking:
        register a tool that may ask to verify with
        ``cancel_on_interruption=False`` so it waits. A call cancelled while
        it waits never runs; the answer still goes only to the firewall.

        The settings below can only add protection. When your policy has a
        setting for the tool, the policy's is used.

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
        settings = {
            "tool_server": self._tool_server,
            "tool_type": tool_type,
            "tool_gated": tool_gated,
            "tool_disclosure": tool_disclosure,
        }

        @functools.wraps(handler)
        async def protected(params: Any) -> None:
            name = str(getattr(params, "function_name", None) or getattr(handler, "__name__", "tool"))
            tool = {"tool_name": name, **{k: v for k, v in settings.items() if v is not None}}
            refusal = await self._check_tool_call(tool, _jsonable(dict(getattr(params, "arguments", None) or {})))
            if refusal is not None:
                await self._wait_for_turn_end()
                await params.result_callback(refusal)
                return
            await handler(_with_result_callback(params, self._checked_result_callback(tool, params.result_callback)))

        protected._autessa_protected = True  # type: ignore[attr-defined]
        return protected

    async def _check_tool_call(self, tool: dict[str, Any], args: Any) -> str | None:
        """Check a tool call. Returns what the model gets instead of running it, or None to run it."""
        fields = {**tool, "args": args}
        result, d = await self._check_step("TOOL_CALL", fields, can_verify=True, can_approve=True)
        if tool["tool_name"] in self.withheld_tools:
            return _STOPPED_TOOL["TOOL_CALL"]  # the model was never offered it
        if d.hold is not None and d.hold.kind == "VERIFY":
            question = await self._ask(result)
            result, d = await self._after_answer(question, "TOOL_CALL", result, fields, can_approve=True)
        return None if d.proceed else d.tool_result or _STOPPED_TOOL["TOOL_CALL"]

    def _checked_result_callback(self, tool: dict[str, Any], result_callback: Any) -> Any:
        """``result_callback`` with each result checked as TOOL_RESULT first."""

        async def checked(result: Any, *, properties: Any = None) -> None:
            if result is not None:
                verdict, d = await self._check_step("TOOL_RESULT", {**tool, "result": _jsonable(result)})
                if d.proceed:
                    result = _redacted(verdict) or result
                else:
                    result = d.tool_result or _STOPPED_TOOL["TOOL_RESULT"]
            await self._wait_for_turn_end()
            if properties is None:
                await result_callback(result)
            else:
                await result_callback(result, properties=properties)

        return checked

    async def cleanup(self) -> None:
        for task in list(self._tasks):
            await self.cancel_task(task)
        self._answer_timer = None
        question, self._question = self._question, None
        if question is not None and not question.passed.done():
            question.passed.set_result(False)  # no answer: a tool call that waits is stopped
        await super().cleanup()
        if self._owns_firewall:
            await self._fw.aclose()
