# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Autessa SecurePass redaction for Pipecat: record the call, redact the full audio afterwards."""

from .processor import BOT_CHANNEL, USER_CHANNEL, AutessaRedactionProcessor, AutessaRedactionResult

__version__ = "0.1.0"

__all__ = ["AutessaRedactionProcessor", "AutessaRedactionResult", "USER_CHANNEL", "BOT_CHANNEL", "__version__"]
