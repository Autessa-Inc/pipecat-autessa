# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A ready-made Pipecat transport for an Autessa phone call."""

from __future__ import annotations

from typing import Any

from .serializer import AutessaCall, AutessaFrameSerializer

__all__ = ["AutessaPhoneTransport"]


def AutessaPhoneTransport(  # noqa: N802 (reads like a class at the call site)
    websocket: Any,
    call: AutessaCall,
    *,
    hang_up_on_end: bool = True,
    on_error: Any = None,
    **params: Any,
) -> Any:
    """A ``FastAPIWebsocketTransport`` set up for an Autessa call (audio in and out, Autessa serializer).

    Args:
        websocket: The accepted FastAPI ``WebSocket`` Autessa connected to.
        call: What :func:`read_start` returned.
        hang_up_on_end: Hang up when the pipeline ends.
        on_error: Called (sync or async) with the typed ``ErrorEvent`` when Autessa refuses
            something, such as a transfer (``TRANSFER_NOT_ALLOWED``). The call continues.
        params: Any other ``FastAPIWebsocketParams`` field.

    Voice activity detection goes on the user aggregator, as usual in Pipecat
    (``LLMUserAggregatorParams(vad_analyzer=SileroVADAnalyzer())``).
    """
    from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport

    serializer = AutessaFrameSerializer(
        call, AutessaFrameSerializer.InputParams(hang_up_on_end=hang_up_on_end), on_error=on_error
    )
    settings: dict[str, Any] = {
        "audio_in_enabled": True,
        "audio_out_enabled": True,
        "add_wav_header": False,
        "serializer": serializer,
    }
    settings.update(params)
    return FastAPIWebsocketTransport(websocket=websocket, params=FastAPIWebsocketParams(**settings))
