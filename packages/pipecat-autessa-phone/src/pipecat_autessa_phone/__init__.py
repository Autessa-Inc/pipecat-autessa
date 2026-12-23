# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Run a Pipecat bot on an Autessa phone number."""

from .serializer import (
    AutessaCall,
    AutessaCallError,
    AutessaFrameSerializer,
    AutessaPhoneErrorFrame,
    ErrorEvent,
    TRANSFER_NOT_ALLOWED,
    hangup_frame,
    mark_frame,
    read_start,
    transfer_frame,
)
from .transport import AutessaPhoneTransport

__version__ = "0.2.1"

__all__ = [
    "AutessaFrameSerializer",
    "AutessaPhoneTransport",
    "AutessaCall",
    "AutessaCallError",
    "AutessaPhoneErrorFrame",
    "ErrorEvent",
    "TRANSFER_NOT_ALLOWED",
    "read_start",
    "transfer_frame",
    "mark_frame",
    "hangup_frame",
    "__version__",
]
