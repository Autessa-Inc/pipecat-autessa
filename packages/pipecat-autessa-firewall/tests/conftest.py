# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Lets the tests import ``talking`` from this folder, and gives them its helpers."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from talking import Bot, play as play_step  # noqa: E402

from pipecat_autessa_firewall import processor as processor_module  # noqa: E402


@pytest.fixture(autouse=True)
def quick_waits(monkeypatch):
    # The caller's turn ends after some seconds of quiet while a question waits; keep tests quick.
    monkeypatch.setattr(processor_module, "ANSWER_WAIT", 0.1)
    monkeypatch.setattr(processor_module, "LATE_WORDS", 0.3)
    monkeypatch.setattr(processor_module, "KEYPAD_PAUSE", 0.2)


@pytest.fixture
def play():
    return play_step


@pytest.fixture
def bot():
    return Bot
