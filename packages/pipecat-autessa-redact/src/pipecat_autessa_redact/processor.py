# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Record a Pipecat call and redact the full recording with Autessa SecurePass."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from loguru import logger
from pipecat.audio.utils import create_stream_resampler
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    OutputAudioRawFrame,
    StartFrame,
    SystemFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from autessa.core import AutessaError
from autessa.redact import AsyncChunkedUpload, AsyncRedact

__all__ = ["AutessaRedactionProcessor", "AutessaRedactionResult", "USER_CHANNEL", "BOT_CHANNEL"]

#: The caller is channel 0; the bot is channel 1.
USER_CHANNEL = 0
BOT_CHANNEL = 1


@dataclass
class AutessaRedactionResult(SystemFrame):
    """The redacted call, sent downstream when the call ends.

    Parameters:
        item_id: The SecurePass item id.
        status: ``COMPLETED`` when redaction finished, ``QUEUED`` or another
            status when it is still running (``wait=False``, or the call was
            cancelled), or ``FAILED``.
        redacted_audio_url: A short-lived link to the redacted recording.
        transcript_url: A short-lived link to the redacted transcript JSON.
        spans: What was redacted: ``{"type", "startMs", "endMs", "channel"}``.
        transcript: The redacted transcript, when ``fetch_transcript=True``.
        error: Why it failed, when it failed.
        item: The full SecurePass item.
    """

    item_id: str | None = None
    status: str = "FAILED"
    redacted_audio_url: str | None = None
    transcript_url: str | None = None
    spans: list[dict[str, Any]] = field(default_factory=list)
    transcript: Any = None
    error: str | None = None
    item: Any = None

    def __str__(self) -> str:
        return f"{self.name}(item: {self.item_id}, status: {self.status}, spans: {len(self.spans)})"


ResultCallback = Callable[[AutessaRedactionResult], Awaitable[None] | None]


class AutessaRedactionProcessor(FrameProcessor):
    """Records the caller and the bot on separate channels and redacts the whole call afterwards.

    During the call every frame passes through unchanged and right away. Put
    it after ``transport.output()`` so it sees both the caller's audio and the
    bot's audio.

    While the call runs, audio is uploaded in chunks every ``chunk_seconds``,
    so a long call is never held in memory. Nothing is redacted live. When an
    ``EndFrame`` or ``CancelFrame`` arrives, the recording is finalized and
    SecurePass redacts the **full** audio. Then an :class:`AutessaRedactionResult`
    goes downstream, ``on_result`` is called, and the ``on_redaction_result``
    event fires. With ``webhook_url``, Autessa also POSTs the result there.

    The end-of-call frame is held only while the last audio is uploaded and
    the recording is finalized. By default (``wait=False``) the result then
    has status ``QUEUED``: get the redacted call later with
    ``AsyncRedact.wait_for_item``, or with ``webhook_url``. With ``wait=True``
    the ``EndFrame`` is also held until redaction finishes, up to ``timeout``
    seconds (900 by default), so the pipeline does not finish until then. A
    ``CancelFrame`` never waits for redaction.

    End the call with ``await worker.queue_frame(EndFrame())`` on your pipeline
    worker or task (for example in
    your transport's ``on_client_disconnected`` handler): without an
    ``EndFrame`` or ``CancelFrame`` the recording is never finalized.

    Args:
        redact: An ``AsyncRedact`` to use. Otherwise one is made from
            ``api_key`` (or ``AUTESSA_API_KEY``).
        external_id: Your id for the call (for example your call id).
        language: ``en``, ``es`` or ``auto``.
        types: What to redact (default: your company's settings).
        redact_options: Any other redaction option, in snake_case, for example
            ``{"payment_segment": False}`` or ``{"keep": ["8005550100"]}``.
        sample_rate: The rate the recording is stored at (default 16000 Hz).
        chunk_seconds: Upload a chunk every this many seconds of audio (default 10).
        wait: Hold the ``EndFrame`` until redaction finishes, so the result
            has the redacted audio (default False; see above).
        timeout: Seconds to wait for redaction when ``wait=True`` (default 900).
        fetch_transcript: Download the redacted transcript into the result.
        on_result: Called with the :class:`AutessaRedactionResult` (sync or async).
    """

    def __init__(
        self,
        *,
        redact: AsyncRedact | None = None,
        api_key: str | None = None,
        external_id: str | None = None,
        language: Literal["en", "es", "auto"] | None = None,
        types: Sequence[str] | None = None,
        redact_options: Mapping[str, Any] | None = None,
        sample_rate: int = 16000,
        chunk_seconds: float = 10.0,
        webhook_url: str | None = None,
        wait: bool = False,
        timeout: float = 900.0,
        fetch_transcript: bool = False,
        on_result: ResultCallback | None = None,
        clock: Callable[[], float] = time.monotonic,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        if chunk_seconds <= 0:
            raise ValueError("chunk_seconds must be more than 0.")
        self._owns_redact = redact is None
        self._redact = redact or AsyncRedact(api_key)
        self._external_id = external_id
        self._language = language
        self._types = list(types) if types is not None else None
        self._redact_options = dict(redact_options or {})
        self._rate = sample_rate
        self._chunk_bytes = min(int(sample_rate * 2 * chunk_seconds), 5 * 1024 * 1024)
        self._webhook_url = webhook_url
        self._wait = wait
        self._timeout = timeout
        self._fetch_transcript = fetch_transcript
        self._on_result = on_result
        self._clock = clock
        self._resamplers = {USER_CHANNEL: create_stream_resampler(), BOT_CHANNEL: create_stream_resampler()}
        self._written = {USER_CHANNEL: 0, BOT_CHANNEL: 0}
        self._start: float | None = None
        self._queue: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue()
        self._upload: AsyncChunkedUpload | None = None
        self._worker: asyncio.Task | None = None
        self._error: str | None = None
        self._done = False
        self.result: AutessaRedactionResult | None = None
        self._register_event_handler("on_redaction_result")

    @property
    def item_id(self) -> str | None:
        return self._upload.item_id if self._upload else None

    # -- frames ----------------------------------------------------------------

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, (EndFrame, CancelFrame)):
            try:
                if not self._done:
                    await self._finish(cancelled=isinstance(frame, CancelFrame))
            finally:
                # Whatever happened to the recording, the call must still end.
                await self.push_frame(frame, direction)
            return

        await self.push_frame(frame, direction)

        if isinstance(frame, StartFrame):
            self._ensure_worker()
        elif isinstance(frame, InputAudioRawFrame):
            await self._capture(USER_CHANNEL, frame.audio, frame.sample_rate, frame.num_channels)
        elif isinstance(frame, OutputAudioRawFrame):
            await self._capture(BOT_CHANNEL, frame.audio, frame.sample_rate, frame.num_channels)

    def _ensure_worker(self) -> None:
        if self._worker is None and not self._done:
            self._worker = self.create_task(self._run_uploads(), name="autessa-redaction-upload")

    async def _capture(self, channel: int, audio: bytes, rate: int, channels: int) -> None:
        if self._done or not audio:
            return
        self._ensure_worker()
        if channels == 2:
            audio = _left_channel(audio)
        if rate != self._rate:
            audio = await self._resamplers[channel].resample(audio, rate, self._rate)
        now = self._clock()
        if self._start is None:
            self._start = now
        # Keep both channels on the same timeline: pad with silence for any gap.
        expected = int((now - self._start) * self._rate) * 2
        gap = expected - len(audio) - self._written[channel]
        if gap > 0:
            gap -= gap % 2
            await self._enqueue(channel, b"\x00" * gap)
        await self._enqueue(channel, audio)

    async def _enqueue(self, channel: int, data: bytes) -> None:
        self._written[channel] += len(data)
        await self._queue.put((channel, data))

    async def _run_uploads(self) -> None:
        try:
            self._upload = await self._redact.chunked(
                "pcm16",
                self._rate,
                channels=2,
                chunk_bytes=self._chunk_bytes,
                **{
                    **self._redact_options,
                    "external_id": self._external_id,
                    "language": self._language,
                    "webhook_url": self._webhook_url,
                    "types": self._types,
                },
            )
        except (AutessaError, ValueError) as err:
            await self._fail(f"Could not start the redaction item: {err}", err)
        while True:
            item = await self._queue.get()
            if item is None:
                return
            if self._upload is None or self._error:
                continue  # keep draining so the call is never held up
            channel, data = item
            try:
                await self._upload.write(data, channel)
            except (AutessaError, ValueError) as err:
                self._close_upload()  # nothing more is sent, so don't keep the audio until the call ends
                await self._fail(f"Could not upload call audio: {err}", err)

    async def _fail(self, message: str, err: Exception) -> None:
        self._error = message
        await self.push_error(message, exception=err)

    def _close_upload(self) -> None:
        """Delete the upload's temporary audio file, unless finishing already did."""
        close = getattr(self._upload, "close", None)  # older autessa-redact releases have no close()
        if close is not None:
            close()

    async def _finish(self, *, cancelled: bool) -> None:
        self._done = True
        if self._worker is not None:
            await self._queue.put(None)
            await self._worker
        try:
            result = await self._finalize(wait=self._wait and not cancelled)
        finally:
            self._close_upload()
        self.result = result
        await self.push_frame(result)
        if self._on_result is not None:
            out = self._on_result(result)
            if inspect.isawaitable(out):
                await out
        await self._call_event_handler("on_redaction_result", result)

    async def _finalize(self, *, wait: bool) -> AutessaRedactionResult:
        if self._upload is None:
            return AutessaRedactionResult(status="FAILED", error=self._error or "No audio was recorded.")
        if self._error:
            return AutessaRedactionResult(item_id=self._upload.item_id, status="FAILED", error=self._error)
        if self._upload.bytes_sent == 0 and not any(self._written.values()):
            return AutessaRedactionResult(item_id=self._upload.item_id, status="FAILED", error="No audio was recorded.")
        try:
            item = await self._upload.finish(wait=wait, timeout=self._timeout)
        except Exception as err:  # noqa: BLE001 - any failure here must still report a result and end the call
            await self.push_error(f"Could not finish redaction: {err}", exception=err)
            return AutessaRedactionResult(item_id=self._upload.item_id, status="FAILED", error=str(err))
        transcript = None
        if self._fetch_transcript and item.transcript_url:
            try:
                transcript = await self._redact.fetch_transcript(item)
            except AutessaError as err:
                logger.warning(f"{self}: could not download the transcript: {err}")
        spans = [s.model_dump(by_alias=True, exclude_none=True) for s in (item.redactions or [])]
        return AutessaRedactionResult(
            item_id=item.item_id or self._upload.item_id,
            status=str(item.status or "QUEUED"),
            redacted_audio_url=item.redacted_audio_url,
            transcript_url=item.transcript_url,
            spans=spans,
            transcript=transcript,
            error=item.error_message or item.error,
            item=item,
        )

    async def cleanup(self) -> None:
        await super().cleanup()
        self._close_upload()  # a call that ended without an EndFrame or CancelFrame
        if self._owns_redact:
            await self._redact.aclose()


def _left_channel(stereo: bytes) -> bytes:
    """The first channel of interleaved 16-bit stereo PCM."""
    out = bytearray()
    for i in range(0, len(stereo) - 3, 4):
        out += stereo[i : i + 2]
    return bytes(out)
