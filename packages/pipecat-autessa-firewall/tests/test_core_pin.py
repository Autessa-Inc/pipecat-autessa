# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Checks never send a field that inspect doesn't take: it refuses those."""

from __future__ import annotations

import json

import httpx
import respx
from pipecat.frames.frames import TranscriptionFrame
from pipecat.tests.utils import run_test

from autessa.core.models import InspectRequest
from autessa.firewall import AsyncFirewall
from pipecat_autessa_firewall import AutessaFirewallProcessor


async def test_only_known_fields_are_sent():
    bodies: list[dict] = []

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"action": "ALLOW", "enforced": True})

    with respx.mock(assert_all_called=False) as router:
        router.post("https://aaf.test/clients/aaf/inspect").mock(side_effect=answer)
        fw = AsyncFirewall("k:s", firewall_id="fw_1", base_url="https://aaf.test")
        proc = AutessaFirewallProcessor(firewall=fw, check="input", session_id="aafs1.test.signed.1.sig")
        await run_test(proc, frames_to_send=[TranscriptionFrame(text="Where is my order?", user_id="caller", timestamp="t")])
        await fw.aclose()
    known = {f.alias or name for name, f in InspectRequest.model_fields.items()}
    assert bodies and all(set(b) <= known and b["firewallId"] == "fw_1" for b in bodies)
