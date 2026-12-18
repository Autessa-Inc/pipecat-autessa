# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The pinned autessa-firewall core is one without the removed inspect ``overrides``."""

from __future__ import annotations

import inspect
import json

import httpx
import respx
from pipecat.frames.frames import TranscriptionFrame
from pipecat.tests.utils import run_test

from autessa.core.models import FirewallInspectRequest, InspectRequest
from autessa.firewall import AsyncFirewall, Firewall
from pipecat_autessa_firewall import AutessaFirewallProcessor


def test_the_core_offers_no_overrides():
    for client in (Firewall, AsyncFirewall):
        assert "overrides" not in inspect.signature(client.inspect).parameters
    for model in (InspectRequest, FirewallInspectRequest):
        assert "overrides" not in model.model_fields


async def test_no_overrides_are_sent():
    bodies: list[dict] = []

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"action": "ALLOW", "enforced": True})

    with respx.mock(assert_all_called=False) as router:
        router.post("https://aaf.test/clients/aaf/inspect").mock(side_effect=answer)
        fw = AsyncFirewall("k:s", base_url="https://aaf.test")
        proc = AutessaFirewallProcessor(firewall=fw, check="input", session_id="aafs1.test.signed.1.sig")
        await run_test(proc, frames_to_send=[TranscriptionFrame(text="Where is my order?", user_id="caller", timestamp="t")])
        await fw.aclose()
    assert bodies and all("overrides" not in b for b in bodies)
