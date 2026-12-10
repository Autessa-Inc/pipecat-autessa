# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The Autessa AI Application Firewall for Pipecat."""

from .processor import (
    NOT_AVAILABLE,
    TOOL_RESULT_WITHHELD,
    AutessaFirewallProcessor,
    tool_definitions_from,
    without_tools,
)

__version__ = "0.1.0"

__all__ = [
    "AutessaFirewallProcessor",
    "tool_definitions_from",
    "without_tools",
    "NOT_AVAILABLE",
    "TOOL_RESULT_WITHHELD",
    "__version__",
]
