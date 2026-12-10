# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Autessa evals for Pipecat: grade each finished call."""

from .grader import AutessaCallGrade, AutessaCallGrader, grade_transcript, to_turns

__version__ = "0.1.0"

__all__ = ["AutessaCallGrader", "AutessaCallGrade", "grade_transcript", "to_turns", "__version__"]
