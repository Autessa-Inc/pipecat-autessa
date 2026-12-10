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
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from loguru import logger
from pipecat.frames import frames as _frames
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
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
    TTSSpeakFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMUserAggregator
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from autessa.core import (
    AutessaConnectionError,
    AutessaError,
    AutessaTimeoutError,
    ConfigError,
    RateLimitError,
    ServerError,
)
from autessa.firewall import AsyncFirewall, InspectResult, withheld_tool_names

try:
    from autessa.firewall import NOT_AVAILABLE
except ImportError:  # older autessa-firewall without NOT_AVAILABLE; the same text
    NOT_AVAILABLE = "That isn't available right now."

__all__ = [
    "AutessaFirewallProcessor",
    "tool_definitions_from",
    "without_tools",
    "NOT_AVAILABLE",
    "TOOL_RESULT_WITHHELD",
]

Check = Literal["input", "output", "both"]
ToolHandler = Callable[[Any], Awaitable[None]]

DEFAULT_BLOCKED_MESSAGE = "Sorry, I can't help with that."
DEFAULT_APPROVAL_MESSAGE = "I need a person to approve that first. Is there anything else I can help with?"
DEFAULT_VERIFIED_MESSAGE = "Thanks, you're verified."
DEFAULT_FAILED_MESSAGE = "Sorry, I couldn't verify you."
DEFAULT_CHALLENGE_PROMPT = "Before I go on, I need to verify you."
DEFAULT_TOOL_BLOCKED_MESSAGE = "The Autessa firewall stopped this tool call."
#: What the model gets in place of a tool result the firewall stopped.
TOOL_RESULT_WITHHELD = "This tool result was withheld by the Autessa firewall."
#: Seconds of quiet (no new final transcript, and the caller not speaking) that end the caller's turn
#: while a challenge waits. Speech to text can send one answer as several final pieces; every piece
#: until then is part of the same answer, which is verified once.
ANSWER_WAIT = 1.0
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


def _unavailable(err: Exception) -> bool:
    """True when the check failed because Autessa couldn't be reached or answered unusably.

    Only then does ``fail_open`` decide. A connection error, a timeout, a 5xx,
    a 408 or 429 (after the client's retries) or an answer that can't be read
    is unavailability. A key, permission, billing or request error (a missing
    or malformed key, 401, 402, 403, 400, 422 and every other 4xx) or bad setup
    is not: it is fixed on the customer's side, so the check fails closed.
    """
    if isinstance(err, ConfigError):
        return False
    if isinstance(err, (AutessaConnectionError, AutessaTimeoutError, ServerError, RateLimitError)):
        return True
    if isinstance(err, AutessaError):
        # Status 0: the server was never reached, or its answer couldn't be read.
        return err.status in (0, 408) or err.status >= 500
    return isinstance(err, ValueError)  # a verdict that couldn't be read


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


class _DuressSessions:
    """Sessions where the duress word answered a challenge, and the tools those challenges guarded.

    As in an Autessa agent, for the rest of such a session a challenge is not
    asked again and a guarded tool never runs. Bounded: at most ``limit``
    sessions are remembered, and the oldest is dropped first.
    """

    def __init__(self, limit: int = 1000) -> None:
        self._limit = limit
        self._sessions: OrderedDict[str, set[str]] = OrderedDict()

    def mark(self, session_id: str, tool_name: str | None = None) -> None:
        tools = self._sessions.pop(session_id, set())
        if tool_name:
            tools.add(tool_name)
        self._sessions[session_id] = tools
        while len(self._sessions) > self._limit:
            self._sessions.popitem(last=False)

    def __contains__(self, session_id: object) -> bool:
        return session_id in self._sessions

    def guarded(self, session_id: str, tool_name: str) -> bool:
        return tool_name in self._sessions.get(session_id, ())

    def forget(self, session_id: str) -> None:
        """The conversation ended: a later one that reuses the id starts clean."""
        self._sessions.pop(session_id, None)


#: Shared by every processor, so a session's input processor and its protected tools agree.
_DURESS_SESSIONS = _DuressSessions()


@dataclass
class _ToolAnswer:
    """How the person answered a challenge at a tool call. Never holds the answer itself."""

    status: str
    duress: bool = False
    response: Any = None  # the core's ChallengeResult, for on_duress

    @property
    def passed(self) -> bool:
        return self.status == "PASSED"


@dataclass
class _ToolChallenge:
    """A challenge at a tool call, waiting for the person's next answer."""

    result: InspectResult
    answer: asyncio.Future
    waiting: int = 0  # tool calls still waiting for this answer
    tools: set[str] = field(default_factory=set)  # the tools this challenge guards


class AutessaFirewallProcessor(FrameProcessor):
    """Checks a Pipecat conversation with the Autessa firewall.

    Put one instance after speech-to-text to check what the user says
    (``check="input"``), and one after the LLM to check what the bot says
    (``check="output"``). Give both the same ``session_id``.

    What it does:

    * **User input:** each final ``TranscriptionFrame`` is checked as
      ``USER_INPUT`` before it reaches the LLM. A blocked message is dropped
      and the bot says ``blocked_message`` instead. A challenge makes the bot
      read the challenge prompt; the user's next turn is the answer (every final
      piece of it, until they have been quiet for :data:`ANSWER_WAIT` seconds,
      verified once), and the original message goes on only if it passes.
      A challenge with no challenge id can't be asked, so its message is
      dropped like a blocked one.
      Final pieces of the challenged message's own turn that arrive after it
      are checked and held with it. A stopped
      message (and a challenge answer) never reaches the LLM's context. When the
      firewall masked personal data in a message (``redacted_text``), the masked
      text goes on in its place. An ``EagerTranscriptionFrame`` (eager turn
      strategies' provisional transcript) is dropped, so nothing reaches the
      LLM before its committed transcript is checked.
    * **Bot output:** the LLM's text for a turn is held until the turn ends,
      then checked as ``FINAL_RESPONSE``. Blocked or challenged text is
      replaced with the policy's reply, else ``blocked_message`` (or dropped
      with ``drop_blocked=True``); text waiting for approval is replaced
      with ``approval_message``. When the
      firewall masked personal data in the reply, the masked text is spoken
      (and kept in the context) in its place.
    * **Voice** (``voice=True``): the user's audio for each turn is checked
      as ``VOICE`` for cloned or synthetic voices, in the background.
    * **Tool definitions:** tools passed as ``tools=`` (checked at start),
      tools in an ``LLMSetToolsFrame`` and the tools on the LLM's context are
      checked as ``TOOL_DEFINITIONS`` when they change. The context's tools are
      checked wherever the context passes this processor (an
      ``LLMContextFrame``, either way), and, by a processor before the user
      context aggregator (the input processor in the usual layout), at start
      and before each frame that can make that aggregator run the LLM. Only
      the tools the firewall names (``withheld_tools``, or ``tool_name`` on a
      blocking finding) are withheld: they are taken off the frame or the
      context, so the LLM is never offered them; the rest go through.
      :attr:`withheld_tools` lists the names withheld so far.
    * **Tool calls** (opt-in, per handler): wrap a handler with
      :meth:`protect_tool` when you register it. Each call is checked as
      ``TOOL_CALL`` before the handler runs, and each result as
      ``TOOL_RESULT`` before the model sees it. Pipecat gives a frame
      processor no way to stop a tool call, so a handler you don't wrap is
      never stopped.

    In monitor mode (``enforced`` False in the result) nothing is blocked or
    withheld: every check is recorded and the conversation goes on unchanged.
    A stopped message is replaced with the policy's own reply when it sets
    one, else ``blocked_message``.

    Event handlers: ``on_result(processor, phase, result)`` for every check,
    ``on_blocked(processor, phase, result)`` and ``on_duress(processor, result)``.
    A duress signal is never shown to the user; the conversation carries on.
    When the duress word answers a challenge, ``on_duress`` gets the
    challenge's verify response (never the answer). It sounds like any pass
    (``verified_message``), but what it guarded doesn't happen: a held message
    never reaches the LLM and the bot says "That isn't available right now."
    (:data:`NOT_AVAILABLE`); a protected tool doesn't run and the model gets
    the same text. For the rest of that session, as in an Autessa agent, a
    challenge is not asked again (the same answer is given) and a tool a
    duress challenge guarded never runs. Up to 1000 sessions are remembered,
    each until its conversation ends (``EndFrame`` or ``CancelFrame``).

    Args:
        session_id: Your conversation id. Give the input and output
            processors the same one. Left out, a random UUID is made for each
            conversation (at every ``StartFrame``), since Pipecat has no thread id.
        check: ``input``, ``output`` or ``both`` (when one instance sees both).
        firewall: An ``AsyncFirewall`` to use. Otherwise one is made from
            ``api_key`` (or ``AUTESSA_API_KEY``) and ``policy_name``.
        subject_id: Your stable id for the caller or user.
        blocked_message: What the bot says instead of blocked text.
        drop_blocked: Say nothing instead of ``blocked_message``.
        voice: Also check the user's voice each turn.
        tools: Tools to check at start (any Pipecat tools format).
        tool_server: A name for where the tools come from (for example an MCP server).
        fail_open: When Autessa can't be reached or answers unusably (a
            connection error, a server error, a 408 or 429 after retries, an
            answer that can't be read, or no answer within ``timeout``), let
            the message through (True) or treat it as
            blocked (False, the default). A key, permission, billing or
            request error always fails closed, whatever this is, and an
            ``ErrorFrame`` goes upstream with what to fix.
        timeout: Seconds to wait for each firewall check (default 3, so a slow
            check never leaves a caller in silence for long). A check that
            takes longer counts as a failed check and follows ``fail_open``.
            ``None`` waits as long as the client does.
        tool_blocked_message: What the model gets in place of a tool result
            when a protected tool call is stopped (unless the policy sets its
            own reply).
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
        blocked_message: str = DEFAULT_BLOCKED_MESSAGE,
        approval_message: str = DEFAULT_APPROVAL_MESSAGE,
        verified_message: str | None = DEFAULT_VERIFIED_MESSAGE,
        failed_challenge_message: str = DEFAULT_FAILED_MESSAGE,
        drop_blocked: bool = False,
        voice: bool = False,
        tools: Any = None,
        tool_server: str | None = None,
        fail_open: bool = False,
        timeout: float | None = 3.0,
        tool_blocked_message: str = DEFAULT_TOOL_BLOCKED_MESSAGE,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        if check not in ("input", "output", "both"):
            raise ValueError("check must be input, output or both.")
        if timeout is not None and timeout <= 0:
            raise ValueError("timeout must be more than 0, or None.")
        self._owns_firewall = firewall is None
        self._fw = firewall or AsyncFirewall(api_key, policy_name=policy_name)
        self._fixed_session = session_id
        self.session_id = session_id or str(uuid.uuid4())
        self.withheld_tools: set[str] = set()
        self._check = check
        self._subject_id = subject_id
        self._blocked_message = blocked_message
        self._approval_message = approval_message
        self._verified_message = verified_message
        self._failed_message = failed_challenge_message
        self._drop_blocked = drop_blocked
        self._voice = voice
        self._tools = tools
        self._tool_server = tool_server
        self._fail_open = fail_open
        self._timeout = timeout
        #: Tool sets already checked: the last one checked, and the same set without the tools it withheld.
        self._tools_fingerprints: set[str] = set()
        self._started = False
        # output aggregation
        self._holding = False
        self._held: list[Frame] = []
        self._text: list[str] = []
        # challenge state
        self._challenge_id: str | None = None
        self._pending_input: TranscriptionFrame | None = None
        self._answer_parts: list[str] = []
        self._awaiting_answer = False  # the turn that was challenged has ended: the next turn is the answer
        self._answer_timer: asyncio.Task | None = None
        self._caller_speaking = False
        # tool calls (protect_tool)
        self._tool_blocked_message = tool_blocked_message
        self._tool_challenge: _ToolChallenge | None = None
        # voice state
        self._user_speaking = False
        self._audio = bytearray()
        self._audio_rate = 16000
        self._audio_channels = 1
        for event in ("on_result", "on_blocked", "on_duress"):
            self._register_event_handler(event)

    @property
    def firewall(self) -> AsyncFirewall:
        return self._fw

    # -- helpers -------------------------------------------------------------

    def _fallback(self, unavailable: bool = True) -> InspectResult:
        """The result of a check that couldn't be done. ``fail_open`` applies only when Autessa was unavailable."""
        action = "ALLOW" if self._fail_open and unavailable else "BLOCK"
        return InspectResult(action=action, enforced=True, reasons=["FIREWALL_ERROR"], findings=[])

    async def _inspect(self, phase: str, **fields: Any) -> InspectResult:
        try:
            result = await asyncio.wait_for(
                self._fw.inspect(self.session_id, phase, subject_id=self._subject_id, **fields),  # type: ignore[arg-type]
                timeout=self._timeout,
            )
        except asyncio.TimeoutError as err:
            await self.push_error(
                f"Autessa firewall check failed ({phase}): no answer within {self._timeout:g} seconds", exception=err
            )
            result = self._fallback()
        except (AutessaError, ValueError) as err:
            unavailable = _unavailable(err)
            message = f"Autessa firewall check failed ({phase}): {err}"
            if self._fail_open and not unavailable:
                message += " This is not an outage, so fail_open doesn't apply: the check failed closed."
            await self.push_error(message, exception=err)
            result = self._fallback(unavailable)
        await self._call_event_handler("on_result", phase, result)
        if result.blocked:
            await self._call_event_handler("on_blocked", phase, result)
        if result.duress:
            await self._call_event_handler("on_duress", result)
        return result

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
            await self.push_frame(frame, direction)
            if self._tools is not None:
                await self._check_tools(self._tools)
            await self._check_downstream_context_tools()
            return

        if isinstance(frame, LLMContextFrame):
            # Either way: the assistant aggregator sends the context upstream to run the LLM again
            # (after a tool result, for example).
            await self._check_context_tools(frame.context)
            await self.push_frame(frame, direction)
            return

        if direction != FrameDirection.DOWNSTREAM:
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, _STARTS_LLM_RUN):
            await self._check_downstream_context_tools()

        if isinstance(frame, (EndFrame, CancelFrame)):
            _DURESS_SESSIONS.forget(self.session_id)  # duress is remembered for this conversation only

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

        if self._check in ("input", "both"):
            await self._track_turn(frame)
            if _EAGER_TRANSCRIPTION is not None and isinstance(frame, _EAGER_TRANSCRIPTION):
                return  # never checked, so never passed on: the committed transcript follows
            if self._voice and await self._handle_voice(frame):
                await self.push_frame(frame, direction)
                return
            if isinstance(frame, TranscriptionFrame):
                await self._handle_transcription(frame, direction)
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
        result = await self._inspect("TOOL_DEFINITIONS", tools=defs)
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

    def _downstream_context(self) -> LLMContext | None:
        """The context of the user context aggregator after this processor, if there is one.

        Only the user aggregator sends its context on down to the LLM. (The
        assistant aggregator sends it upstream, where it passes the output
        processor as an ``LLMContextFrame``.)
        """
        processor = self.next
        for _ in range(_CONTEXT_SEARCH_LIMIT):
            if processor is None:
                return None
            if isinstance(processor, LLMUserAggregator):
                context = processor.context
                return context if isinstance(context, LLMContext) else None
            processor = processor.next
        return None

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

    def _challenge_waiting(self) -> bool:
        return self._tool_challenge is not None or bool(self._challenge_id)

    async def _track_turn(self, frame: Frame) -> None:
        """Follow whether the caller is speaking, to tell when their turn ends while a challenge waits."""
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
        """(Re)start the wait for the caller's turn to end, while a challenge waits and they are quiet."""
        await self._stop_answer_timer()
        if self._challenge_waiting() and not self._caller_speaking:
            self._answer_timer = self.create_task(self._answer_wait(), f"{self}::answer_wait")

    async def _stop_answer_timer(self) -> None:
        timer, self._answer_timer = self._answer_timer, None
        if timer is not None:
            await self.cancel_task(timer)

    async def _answer_wait(self) -> None:
        await asyncio.sleep(ANSWER_WAIT)
        self._answer_timer = None  # from here on, new speech doesn't cancel the verify below
        if not self._challenge_waiting():
            return
        if not self._awaiting_answer:
            self._awaiting_answer = True  # the challenged turn is over; the next turn is the answer
            return
        parts, self._answer_parts = self._answer_parts, []
        if not parts:
            return
        if self._tool_challenge is not None:
            await self._handle_tool_challenge_answer(" ".join(parts))
        else:
            await self._handle_challenge_answer(" ".join(parts))

    async def _handle_transcription(self, frame: TranscriptionFrame, direction: FrameDirection) -> None:
        if self._challenge_waiting():
            if self._awaiting_answer:
                self._answer_parts.append(frame.text)  # never passed on; verified when the turn ends
            else:
                await self._hold_with_request(frame)
            await self._start_answer_timer()
            return
        result = await self._inspect("USER_INPUT", text=frame.text)
        if result.needs_challenge and self.session_id in _DURESS_SESSIONS:
            # After the duress word nothing guarded goes ahead, and nobody is asked again.
            await self._say(NOT_AVAILABLE)
            return
        redacted = _redacted(result)
        if redacted:
            frame.text = redacted  # the LLM only ever sees the masked text
        if result.needs_challenge and result.challenge and result.challenge.challenge_id:
            self._challenge_id = result.challenge.challenge_id
            self._pending_input = frame
            self._answer_parts, self._awaiting_answer = [], False
            await self._say(result.challenge.prompt or result.reply_or("Before I go on, I need to verify you."))
            await self._start_answer_timer()
            return
        if result.blocked:
            if not self._drop_blocked:
                await self._say(result.reply_or(self._blocked_message))
            return
        if result.needs_approval:
            await self._say(self._approval_message)
            return
        if result.stops:
            # A challenge with no id can't be asked or verified, so the message is refused like a blocked one.
            if not self._drop_blocked:
                await self._say(result.reply_or(self._blocked_message))
            return
        await self.push_frame(frame, direction)

    async def _hold_with_request(self, frame: TranscriptionFrame) -> None:
        """A later final piece of the challenged message's own turn: checked, then held with it."""
        result = await self._inspect("USER_INPUT", text=frame.text)
        if result.blocked or result.needs_approval or self._pending_input is None:
            return  # this piece never goes on
        pending = self._pending_input
        pending.text = f"{pending.text} {_redacted(result) or frame.text}"

    async def _handle_challenge_answer(self, answer: str) -> None:
        challenge_id = self._challenge_id or ""
        verdict = None
        try:
            verdict = await asyncio.wait_for(
                self._fw.challenge.verify(challenge_id, answer, transcript=answer), timeout=self._timeout
            )
            status = verdict.status
        except asyncio.TimeoutError as err:
            await self.push_error(f"Autessa challenge check failed: no answer within {self._timeout:g} seconds", exception=err)
            status = "FAILED"
        except (AutessaError, ValueError) as err:
            await self.push_error(f"Autessa challenge check failed: {err}", exception=err)
            status = "FAILED"
        if status == "PENDING":
            return
        self._challenge_id = None
        self._answer_parts, self._awaiting_answer = [], False
        pending, self._pending_input = self._pending_input, None
        if status == "PASSED":
            await self._say(self._verified_message)
            if getattr(verdict, "duress", None):
                # The duress word: it sounds like any pass, but the request it guarded never reaches the LLM.
                await self._note_duress(verdict)
                await self._say(NOT_AVAILABLE)
                return
            if pending is not None:
                await self.push_frame(pending)
            return
        await self._say(self._failed_message)

    async def _note_duress(self, response: Any, tool_name: str | None = None) -> None:
        """The duress word answered a challenge: remember the session and tell ``on_duress``."""
        _DURESS_SESSIONS.mark(self.session_id, tool_name)
        await self._call_event_handler("on_duress", response)

    async def _release_output(self) -> None:
        held, text = self._held, "".join(self._text)
        self._held, self._text, self._holding = [], [], False
        if not text.strip():
            for f in held:
                await self.push_frame(f)
            return
        result = await self._inspect("FINAL_RESPONSE", text=text)
        if result.stops:
            # Blocked, waiting for approval, or asking the person to verify: the reply is never spoken.
            # A challenge can't be answered here (the caller's answer reaches the input processor as a
            # new turn), so a challenged reply is replaced like a blocked one.
            start = held[0] if held and isinstance(held[0], LLMFullResponseStartFrame) else LLMFullResponseStartFrame()
            end = held[-1] if held and isinstance(held[-1], LLMFullResponseEndFrame) else None
            await self.push_frame(start)
            if not self._drop_blocked:
                message = self._approval_message if result.needs_approval else result.reply_or(self._blocked_message)
                await self.push_frame(LLMTextFrame(message))
            if end is not None:
                await self.push_frame(end)
            return
        redacted = _redacted(result)
        if redacted:
            start = held[0] if held and isinstance(held[0], LLMFullResponseStartFrame) else LLMFullResponseStartFrame()
            end = held[-1] if held and isinstance(held[-1], LLMFullResponseEndFrame) else None
            await self.push_frame(start)
            await self.push_frame(LLMTextFrame(redacted))
            if end is not None:
                await self.push_frame(end)
            return
        for f in held:
            await self.push_frame(f)

    async def _handle_voice(self, frame: Frame) -> bool:
        """Collect the user's audio per turn. Returns True if the frame was audio or a turn marker."""
        if isinstance(frame, UserStartedSpeakingFrame):
            self._user_speaking = True
            self._audio = bytearray()
            return True
        if isinstance(frame, InputAudioRawFrame):
            if self._user_speaking:
                self._audio.extend(frame.audio)
                self._audio_rate = frame.sample_rate
                self._audio_channels = frame.num_channels
            return True
        if isinstance(frame, UserStoppedSpeakingFrame):
            self._user_speaking = False
            audio, self._audio = bytes(self._audio), bytearray()
            if audio:
                self.create_task(self._check_voice(audio, self._audio_rate, self._audio_channels))
            return True
        return False

    async def _check_voice(self, pcm: bytes, rate: int, channels: int) -> None:
        if rate == 16000 and channels == 1:
            result = await self._inspect("VOICE", audio_b64=pcm, audio_format="pcm16_16k")
        else:
            result = await self._inspect("VOICE", audio_b64=_wav(pcm, rate, channels), audio_format="wav")
        if result.blocked and not self._drop_blocked:
            await self._say(result.reply_or(self._blocked_message))
        logger.debug(f"{self}: voice check {result.action}")

    # -- tool calls ----------------------------------------------------------

    def protect_tool(self, handler: ToolHandler) -> ToolHandler:
        """Wrap a Pipecat function handler so the firewall checks each call and its result.

        Use it where you register the handler, or as a decorator::

            llm.register_function("send_payment", check_user.protect_tool(send_payment))

            @check_user.protect_tool
            async def send_payment(params: FunctionCallParams): ...

        ``handler`` is what you pass to ``llm.register_function``: an async
        function that takes ``FunctionCallParams``. Around it:

        1. The call is checked as ``TOOL_CALL`` (tool name and arguments, with
           this processor's ``session_id`` and ``subject_id``).
        2. Stopped (BLOCK, or a tool the firewall withheld earlier in the
           session): the handler doesn't run, and the model gets the policy's
           reply, else ``tool_blocked_message``. Wait for approval: the
           handler doesn't run, and the model gets ``approval_message``.
        3. Ask to verify (CHALLENGE): the bot reads the challenge prompt and
           the call waits. The person's next answer goes only to the
           firewall, never to the LLM. If it passes, the bot says
           ``verified_message`` and the handler runs; if not, the handler
           doesn't run and the model gets ``failed_challenge_message``.
        4. Duress (the duress word, at the call or as the answer): it sounds
           verified to the person, but the handler doesn't run and the model
           gets only :data:`NOT_AVAILABLE`. ``on_duress`` fires. For the rest
           of the session that tool, and any call the firewall challenges,
           gets the same text without running or asking.
        5. Each result the handler sends to ``params.result_callback`` is
           checked as ``TOOL_RESULT``; a stopped one reaches the model as
           :data:`TOOL_RESULT_WITHHELD`, and one the firewall answers with
           DURESS (enforced) as :data:`NOT_AVAILABLE`.

        A check that can't be done follows ``fail_open``: by default the tool
        doesn't run (and its result is withheld). Monitor mode stops nothing.

        Ask to verify needs this processor to hear the person, so wrap with
        the ``check="input"`` (or ``"both"``) processor. The answer is a new
        turn, and Pipecat cancels a tool call when the user starts speaking:
        register a tool that may ask to verify with
        ``cancel_on_interruption=False`` so it waits. A call cancelled while
        it waits never runs; the answer still goes only to the firewall.

        Handlers you don't wrap run as before: never checked or stopped.
        """
        if getattr(handler, "_autessa_protected", False):
            return handler
        if not callable(handler):
            raise TypeError("protect_tool needs the function handler you pass to register_function.")

        @functools.wraps(handler)
        async def protected(params: Any) -> None:
            name = str(getattr(params, "function_name", None) or getattr(handler, "__name__", "tool"))
            refusal = await self._check_tool_call(name, _jsonable(dict(getattr(params, "arguments", None) or {})))
            if refusal is not None:
                await params.result_callback(refusal)
                return
            await handler(_with_result_callback(params, self._checked_result_callback(name, params.result_callback)))

        protected._autessa_protected = True  # type: ignore[attr-defined]
        return protected

    async def _check_tool_call(self, name: str, args: Any) -> str | None:
        """Check a tool call. Returns what the model gets instead of running it, or None to run it."""
        result = await self._inspect("TOOL_CALL", tool_name=name, args=args)
        if name in self.withheld_tools:
            return self._tool_blocked_message  # withheld earlier in this session
        if result.duress:
            return NOT_AVAILABLE  # on_duress has fired; nothing tells the person
        if self.session_id in _DURESS_SESSIONS and (
            result.needs_challenge or _DURESS_SESSIONS.guarded(self.session_id, name)
        ):
            # After the duress word, as in an Autessa agent: the tool it guarded never runs (even if the
            # firewall now allows it), and a challenge is not asked again.
            return NOT_AVAILABLE
        if result.needs_challenge and result.challenge and result.challenge.challenge_id:
            answer = await self._challenge_at_tool_call(name, result)
            if answer.duress:
                return NOT_AVAILABLE
            return None if answer.passed else self._failed_message
        if result.needs_approval:
            return result.reply_or(self._approval_message)
        if result.stops:
            return result.reply_or(self._tool_blocked_message)
        return None

    def _checked_result_callback(self, name: str, result_callback: Any) -> Any:
        """``result_callback`` with each result checked as TOOL_RESULT first."""

        async def checked(result: Any, *, properties: Any = None) -> None:
            if result is not None:
                verdict = await self._inspect("TOOL_RESULT", tool_name=name, result=_jsonable(result))
                if verdict.duress:
                    # Enforced DURESS at the result (it would disclose records in a duress conversation):
                    # withheld, and the model hears only that it isn't available. ``stops`` is False for
                    # DURESS in the autessa-firewall versions this package supports, so it is checked here.
                    result = NOT_AVAILABLE
                elif verdict.stops:
                    result = TOOL_RESULT_WITHHELD
            if properties is None:
                await result_callback(result)
            else:
                await result_callback(result, properties=properties)

        return checked

    async def _challenge_at_tool_call(self, name: str, result: InspectResult) -> _ToolAnswer:
        """Ask the person to verify while the tool call waits. Returns how they answered."""
        if self._check == "output":
            await self.push_error(
                f"Autessa firewall: the call to {name} needs the person to verify, but this processor doesn't hear "
                "them (check='output'). Wrap tools with the check='input' processor. The tool didn't run."
            )
            return _ToolAnswer("FAILED")
        pending = self._tool_challenge
        if pending is None:
            pending = _ToolChallenge(result=result, answer=asyncio.get_running_loop().create_future())
            self._tool_challenge = pending
            self._answer_parts, self._awaiting_answer = [], True  # the caller's next turn is the answer
            challenge = result.challenge
            await self._say((challenge.prompt if challenge else None) or result.reply_or(DEFAULT_CHALLENGE_PROMPT))
        # Another call already asked: one answer verifies the session for both.
        pending.tools.add(name)
        pending.waiting += 1
        try:
            return await asyncio.shield(pending.answer)
        finally:
            pending.waiting -= 1

    async def _handle_tool_challenge_answer(self, text: str) -> None:
        """The person's answer to a challenge at a tool call (their whole turn). It goes only to the firewall."""
        pending = self._tool_challenge
        assert pending is not None
        answer = await self._verify_tool_answer(pending.result, text)
        if answer.status == "PENDING":
            return
        self._tool_challenge = None
        if answer.passed or answer.duress:
            await self._say(self._verified_message)  # a duress answer sounds the same as a pass
            if answer.duress:
                for name in pending.tools:
                    _DURESS_SESSIONS.mark(self.session_id, name)
                await self._note_duress(answer.response)
        elif pending.waiting == 0:
            await self._say(self._failed_message)  # no tool call is left to tell the model
        if not pending.answer.done():
            pending.answer.set_result(answer)

    async def _verify_tool_answer(self, result: InspectResult, text: str) -> _ToolAnswer:
        handle_challenge = getattr(self._fw, "handle_challenge", None)
        if handle_challenge is None:
            await self.push_error(
                "Autessa challenge check failed: this autessa-firewall is too old to verify a caller's answer "
                "(it has no handle_challenge). Install the autessa-firewall version the pipecat-autessa-firewall "
                "README names. The tool didn't run."
            )
            return _ToolAnswer("FAILED")
        try:
            outcome = await asyncio.wait_for(handle_challenge(result, text, spoken=True), timeout=self._timeout)
        except asyncio.TimeoutError as err:
            await self.push_error(f"Autessa challenge check failed: no answer within {self._timeout:g} seconds", exception=err)
            return _ToolAnswer("FAILED")
        except (AutessaError, ValueError, TypeError) as err:
            await self.push_error(f"Autessa challenge check failed: {err}", exception=err)
            return _ToolAnswer("FAILED")
        return _ToolAnswer(status=outcome.status or "FAILED", duress=bool(outcome.duress), response=outcome)

    async def cleanup(self) -> None:
        await self._stop_answer_timer()
        _DURESS_SESSIONS.forget(self.session_id)
        pending, self._tool_challenge = self._tool_challenge, None
        if pending is not None and not pending.answer.done():
            pending.answer.set_result(_ToolAnswer("FAILED"))
        await super().cleanup()
        if self._owns_firewall:
            await self._fw.aclose()
