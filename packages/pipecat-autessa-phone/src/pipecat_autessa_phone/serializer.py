# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Connect a Pipecat pipeline to an Autessa phone number (EXTERNAL_AGENT, AUDIO mode)."""

from __future__ import annotations

import base64
import inspect
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from loguru import logger
from pipecat.audio.dtmf.types import KeypadEntry
from pipecat.audio.utils import create_stream_resampler
from pipecat.frames.frames import (
    AudioRawFrame,
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    InputDTMFFrame,
    InterruptionFrame,
    LLMMessagesAppendFrame,
    OutputTransportMessageFrame,
    OutputTransportMessageUrgentFrame,
)
from pipecat.processors.frame_processor import FrameProcessorSetup
from pipecat.serializers.base_serializer import FrameSerializer

from autessa.phone import protocol

try:  # Pipecat 1.16 and later: G.711 conversion on its own, resampling is ours.
    from pipecat.audio import g711 as _g711
except ImportError:  # Pipecat 1.15: the combined helpers (removed in Pipecat 2).
    _g711 = None
    from pipecat.audio.utils import pcm_to_ulaw as _legacy_pcm_to_ulaw
    from pipecat.audio.utils import ulaw_to_pcm as _legacy_ulaw_to_pcm

__all__ = [
    "AutessaFrameSerializer",
    "AutessaCall",
    "AutessaCallError",
    "AutessaPhoneErrorFrame",
    "ErrorEvent",
    "TRANSFER_NOT_ALLOWED",
    "read_start",
    "transfer_frame",
    "mark_frame",
    "hangup_frame",
]


ErrorEvent = protocol.ErrorEvent
TRANSFER_NOT_ALLOWED = protocol.TRANSFER_NOT_ALLOWED
ErrorCallback = Callable[[protocol.ErrorEvent], "Awaitable[None] | None"]


class AutessaCallError(Exception):
    """The websocket did not start like an Autessa call, or the auth check failed."""


@dataclass
class AutessaPhoneErrorFrame(LLMMessagesAppendFrame):
    """Autessa refused something during the call, for example a transfer. The call goes on.

    It is an ``LLMMessagesAppendFrame``, so the context aggregator adds a short
    note to the LLM context (and, for a refused transfer, runs the LLM so the
    agent can tell the caller). Any processor can also read it.

    Parameters:
        code: The error code, such as ``TRANSFER_NOT_ALLOWED``.
        error_message: Autessa's plain-language message.
        event: The typed ``ErrorEvent`` from ``autessa.phone.protocol``.
    """

    code: str = ""
    error_message: str = ""
    event: protocol.ErrorEvent | None = field(default=None, repr=False)

    @property
    def transfer_not_allowed(self) -> bool:
        """True when a transfer was refused because the number is not on the allow-list."""
        return self.code == TRANSFER_NOT_ALLOWED

    def __str__(self) -> str:
        return f"{self.name}(code: {self.code}, message: {self.error_message})"


def _note(event: protocol.ErrorEvent) -> str:
    if event.transfer_not_allowed:
        target = f" to {event.to}" if event.to else ""
        return (
            f"The call transfer{target} was not allowed: {event.message} "
            "The caller is still on the line. Tell them you can't transfer the call there, and keep helping."
        )
    return f"The phone system reported a problem ({event.code}): {event.message} The call is still connected."


@dataclass
class AutessaCall:
    """The ``start`` message Autessa sends when a call connects."""

    call_id: str
    number_id: str | None
    from_number: str | None
    to_number: str | None
    sample_rate: int
    raw: dict[str, Any]


async def read_start(websocket: Any, *, auth_secret: str | None = None, max_messages: int = 5) -> AutessaCall:
    """Read the first message of a call and check it.

    Args:
        websocket: A FastAPI/Starlette ``WebSocket`` (already accepted).
        auth_secret: The value of the Autessa Secret named in the number's
            ``authSecretName``. When set, the call must carry it.

    Raises:
        AutessaCallError: if the first message is not a valid ``start``, or the auth check fails.
    """
    for _ in range(max_messages):
        raw = await websocket.receive_text()
        try:
            msg = protocol.parse_message(raw)
        except protocol.ProtocolError as err:
            raise AutessaCallError(f"Not an Autessa call: {err}") from None
        if msg["event"] != "start":
            continue
        if not protocol.check_auth(msg, auth_secret):
            raise AutessaCallError("The call's auth value does not match.")
        return AutessaCall(
            call_id=msg["callId"],
            number_id=msg.get("numberId"),
            from_number=msg.get("from"),
            to_number=msg.get("to"),
            sample_rate=int(msg.get("sampleRateHz") or protocol.SAMPLE_RATE_HZ),
            raw=msg,
        )
    raise AutessaCallError("No start message arrived.")


def transfer_frame(to: str) -> OutputTransportMessageUrgentFrame:
    """A frame that tells Autessa to transfer the call to ``to``."""
    return OutputTransportMessageUrgentFrame(message={"event": "transfer", "to": to})


def mark_frame(name: str) -> OutputTransportMessageFrame:
    """A frame that puts a named marker in the outgoing audio."""
    return OutputTransportMessageFrame(message={"event": "mark", "name": name})


def hangup_frame() -> OutputTransportMessageUrgentFrame:
    """A frame that tells Autessa to end the call now."""
    return OutputTransportMessageUrgentFrame(message={"event": "hangup"})


class AutessaFrameSerializer(FrameSerializer):
    """Speaks Autessa's phone websocket protocol (AUDIO mode).

    * Caller audio (``media``, mu-law 8 kHz) becomes ``InputAudioRawFrame`` at the pipeline's rate.
    * Keypad presses (``dtmf``) become ``InputDTMFFrame``.
    * Bot audio becomes ``media`` messages; an interruption sends ``clear``.
    * ``EndFrame`` or ``CancelFrame`` sends ``hangup`` (turn off with ``hang_up_on_end=False``).
    * Use :func:`transfer_frame`, :func:`mark_frame` and :func:`hangup_frame` for the other controls.
    * An ``error`` message (for example a transfer refused with ``TRANSFER_NOT_ALLOWED``)
      becomes an :class:`AutessaPhoneErrorFrame` that adds a note to the LLM context, and
      ``on_error`` is called with the typed ``ErrorEvent``. The call and the websocket stay open.
    """

    class InputParams(FrameSerializer.InputParams):
        """Settings.

        Parameters:
            sample_rate: The pipeline's input rate. Defaults to the pipeline's.
            hang_up_on_end: Send ``hangup`` when the pipeline ends.
            error_role: The LLM context role of the note added for an ``error`` message.
            run_llm_on_transfer_refused: Run the LLM after a refused transfer, so the agent answers the caller.
        """

        sample_rate: int | None = None
        hang_up_on_end: bool = True
        error_role: str = "system"
        run_llm_on_transfer_refused: bool = True

    def __init__(
        self,
        call: AutessaCall | None = None,
        params: InputParams | None = None,
        *,
        on_error: ErrorCallback | None = None,
        **kwargs: Any,
    ) -> None:
        params = params or AutessaFrameSerializer.InputParams()
        super().__init__(params, **kwargs)
        self._params: AutessaFrameSerializer.InputParams = params
        self._on_error = on_error
        self._call = call
        self._wire_rate = call.sample_rate if call else protocol.SAMPLE_RATE_HZ
        self._sample_rate = 0
        self._in = self._resampler()
        self._out = self._resampler()
        self._out_rate = 0
        self._hung_up = False

    def _resampler(self) -> Any:
        if _g711 is not None:
            return create_stream_resampler()
        return create_stream_resampler(clear_after_secs=self._params.resampler_clear_after_secs)

    async def _pcm_to_ulaw(self, frame: AudioRawFrame) -> bytes:
        if _g711 is None:
            return await _legacy_pcm_to_ulaw(frame.audio, frame.sample_rate, self._wire_rate, self._out)
        # A stream resampler converts from one rate; audio at another rate starts a new one.
        if self._out_rate and frame.sample_rate != self._out_rate:
            self._out = self._resampler()
        self._out_rate = frame.sample_rate
        pcm = await self._out.resample(frame.audio, frame.sample_rate, self._wire_rate)
        return _g711.pcm_to_ulaw(pcm) if pcm else b""

    async def _ulaw_to_pcm(self, ulaw: bytes) -> bytes:
        rate = self._sample_rate or self._wire_rate
        if _g711 is None:
            return await _legacy_ulaw_to_pcm(ulaw, self._wire_rate, rate, self._in)
        return await self._in.resample(_g711.ulaw_to_pcm(ulaw), self._wire_rate, rate)

    async def _reset_out(self) -> None:
        """Drop bot audio still held in the resampler, so none of it plays after a ``clear``."""
        reset = getattr(self._out, "reset", None)
        if _g711 is not None and callable(reset):
            await reset()

    @property
    def call(self) -> AutessaCall | None:
        return self._call

    async def setup(self, setup: FrameProcessorSetup) -> None:
        self._sample_rate = self._params.sample_rate or setup.audio_in_sample_rate

    async def serialize(self, frame: Frame) -> str | bytes | None:
        if isinstance(frame, (EndFrame, CancelFrame)):
            if self._params.hang_up_on_end and not self._hung_up:
                self._hung_up = True
                return protocol.hangup()
            return None
        if isinstance(frame, InterruptionFrame):
            await self._reset_out()
            return protocol.clear()
        if isinstance(frame, AudioRawFrame):
            ulaw = await self._pcm_to_ulaw(frame)
            if not ulaw:
                return None
            return protocol.media(base64.b64encode(ulaw).decode("ascii"))
        if isinstance(frame, (OutputTransportMessageFrame, OutputTransportMessageUrgentFrame)):
            if self.should_ignore_frame(frame):
                return None
            message = frame.message
            if isinstance(message, dict) and message.get("event") == "hangup":
                self._hung_up = True
            return json.dumps(message)
        return None

    async def deserialize(self, data: str | bytes) -> Frame | None:
        try:
            msg = protocol.parse_message(data)
        except protocol.ProtocolError as err:
            logger.warning(f"{self}: ignored a message: {err}")
            return None
        event = msg["event"]
        if event == "media":
            pcm = await self._ulaw_to_pcm(protocol.decode_media(msg))
            if not pcm:
                return None
            return InputAudioRawFrame(audio=pcm, num_channels=1, sample_rate=self._sample_rate or self._wire_rate)
        if event == "dtmf":
            try:
                return InputDTMFFrame(KeypadEntry(str(msg["digit"])))
            except ValueError:
                return None
        if event == "error":
            return await self._error_frame(msg)
        if event == "start" and self._call is None:
            self._call = AutessaCall(
                call_id=msg["callId"],
                number_id=msg.get("numberId"),
                from_number=msg.get("from"),
                to_number=msg.get("to"),
                sample_rate=int(msg.get("sampleRateHz") or protocol.SAMPLE_RATE_HZ),
                raw=msg,
            )
        return None

    async def _error_frame(self, msg: dict[str, Any]) -> AutessaPhoneErrorFrame | None:
        refused = protocol.error_event(msg)
        if refused is None:
            return None
        logger.info(f"{self}: Autessa refused a request ({refused.code}): {refused.message}")
        if self._on_error is not None:
            out = self._on_error(refused)
            if inspect.isawaitable(out):
                await out
        return AutessaPhoneErrorFrame(
            messages=[{"role": self._params.error_role, "content": _note(refused)}],
            run_llm=bool(refused.transfer_not_allowed and self._params.run_llm_on_transfer_refused),
            code=refused.code,
            error_message=refused.message,
            event=refused,
        )
