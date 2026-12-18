# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The README's "What it checks" table names every phase the processor checks."""

from __future__ import annotations

import re
from pathlib import Path
from typing import get_args

from autessa.firewall import Phase

README = Path(__file__).resolve().parents[1] / "README.md"


def test_readme_names_every_point():
    rows = re.findall(r"^\| ([A-Z_]+)\b.*\| ", README.read_text(encoding="utf-8"), re.M)
    assert set(rows) == set(get_args(Phase))  # test_decisions.py shows that each of them is checked
