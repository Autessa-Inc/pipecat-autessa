# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Tests for AutessaCardFunctions, with mocked HTTP (no network). All data is synthetic."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import httpx
import pytest
import respx
from pipecat.services.llm_service import LLMService

from autessa.cards import AsyncAutessaCards
from pipecat_autessa_cards import CARD_FUNCTION_NAMES, AutessaCardFunctions

BASE = "https://api.test"
CARD = "0b6f3c1e-8a2d-4c57-9e10-2f4a6b8c0d11"
REQ = "7d3e5a10-2b4c-4e8f-9a61-0c5d2f7b8e94"
VENDOR = "5a9c1d2e-3f40-4b51-8c62-7d83e94f0a15"
NUMBER = "4242424242424242"


def _intent(status, **extra):
    body = {"id": REQ, "cardId": CARD, "type": "PURCHASE", "status": status, "merchantName": "Staples",
            "amountCents": 4250, "currency": "usd"}
    body.update(extra)
    return httpx.Response(200, json={"request": body})


def _functions(**kw):
    return AutessaCardFunctions(cards=AsyncAutessaCards("kid:sec", base_url=BASE), **kw)


async def _run(functions, name, args):
    said = []

    async def result_callback(result, *, properties=None):
        said.append(result)

    await functions.handlers[name](SimpleNamespace(arguments=args, result_callback=result_callback))
    assert len(said) == 1
    return said[0]


@pytest.fixture(autouse=True)
def no_real_waits(monkeypatch):
    now = [0.0]

    async def fake_sleep(seconds, *a, **k):
        now[0] += seconds

    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr("asyncio.sleep", fake_sleep)


def test_schemas_and_registration_on_a_pipecat_llm():
    functions = _functions()
    assert [s.name for s in functions.function_schemas] == list(CARD_FUNCTION_NAMES)
    assert [s.name for s in functions.tools_schema().standard_tools] == list(CARD_FUNCTION_NAMES)
    purchase = functions.function_schemas[0]
    assert purchase.required == ["merchant", "amountCents", "reason"]
    assert purchase.description.startswith("Ask to buy something once.")
    llm = LLMService()
    functions.register(llm)
    for name in CARD_FUNCTION_NAMES:
        assert llm.has_function(name)
    only = _functions(only=["request_purchase", "check_payment_request"])
    assert list(only.handlers) == ["request_purchase", "check_payment_request"]
    assert "pay_bill" not in _functions(exclude=["pay_bill"]).handlers


@respx.mock
async def test_purchase_then_check_until_approved():
    respx.post(f"{BASE}/clients/cards/cards").mock(return_value=httpx.Response(200, json={"cards": [{"id": CARD}]}))
    create = respx.post(f"{BASE}/clients/cards/intents").mock(return_value=_intent("PENDING_APPROVAL"))
    get = respx.post(f"{BASE}/clients/cards/intents/get").mock(return_value=_intent("PENDING_APPROVAL"))
    seen = []
    functions = _functions(check_wait_seconds=5, on_request=lambda r: seen.append(r.status))

    said = await _run(functions, "request_purchase", {"merchant": "Staples", "amountCents": 4250, "reason": "Paper"})
    assert said == (f"Waiting for a person to approve: purchase of $42.50 at Staples. A person was asked to approve it. "
                    f"Request {REQ}. Call check_payment_request with this request id to wait for the decision.")
    assert json.loads(create.calls.last.request.content)["cardId"] == CARD

    said = await _run(functions, "check_payment_request", {"requestId": REQ})
    assert said.endswith(f"Request {REQ}. It is still waiting: call check_payment_request again with the same request id.")
    assert json.loads(get.calls[0].request.content) == {"id": REQ, "waitSeconds": 5}

    get.mock(return_value=_intent("APPROVED", cardSummary=f"card ready {NUMBER}"))

    said = await _run(functions, "check_payment_request", {"requestId": REQ})
    assert said.startswith("Approved: purchase of $42.50 at Staples. card ready [card number removed].")
    assert NUMBER not in said
    assert seen[0] == "PENDING_APPROVAL" and seen[-1] == "APPROVED"


@respx.mock
async def test_subscription_bill_cancel_and_lists():
    create = respx.post(f"{BASE}/clients/cards/intents").mock(return_value=_intent(
        "DECLINED", type="BILL_PAY", merchantName=None, invoiceRef="INV-1", declineReason="Duplicate bill"))
    respx.post(f"{BASE}/clients/cards/intents/cancel").mock(return_value=_intent("CANCELED"))
    respx.post(f"{BASE}/clients/cards/cards").mock(return_value=httpx.Response(200, json={"cards": [{"id": CARD, "name": "Ops"}]}))
    respx.post(f"{BASE}/clients/cards/balance").mock(return_value=httpx.Response(200, json={"spendableCents": 5000}))
    respx.post(f"{BASE}/clients/cards/vendors").mock(return_value=httpx.Response(200, json={"vendors": []}))
    respx.post(f"{BASE}/clients/cards/vendors/propose").mock(
        return_value=httpx.Response(200, json={"vendor": {"id": VENDOR, "name": "Acme", "status": "PENDING_DETAILS"}}))
    f = _functions(card_id=CARD)

    await _run(f, "request_subscription", {"merchant": "Figma", "amountPerCycleCents": 1500, "cadence": "MONTHLY", "reason": "Seat"})
    assert json.loads(create.calls.last.request.content)["type"] == "SUBSCRIPTION"
    said = await _run(f, "pay_bill", {"vendorId": VENDOR, "amountCents": 48000, "invoiceRef": "INV-1"})
    assert said.startswith(f"Declined: bill payment of $42.50 for invoice INV-1. Reason: Duplicate bill. Request {REQ}.")
    assert await _run(f, "cancel_payment_request", {"requestId": REQ}) == f"Canceled: purchase of $42.50 at Staples. Request {REQ}."
    assert await _run(f, "list_payment_cards", {}) == (
        f"Cards you may pay with:\n- Ops (id {CARD}): ACTIVE, a single-use card per purchase, bill pay off.")
    assert await _run(f, "card_balance", {}) == "Can pay up to $50.00 in one payment right now."
    assert await _run(f, "list_vendors", {}) == "No vendors yet. Suggest one with propose_vendor."
    assert (await _run(f, "propose_vendor", {"name": "Acme"})).startswith(f"Suggested Acme (id {VENDOR}).")


@respx.mock
async def test_errors_become_short_sentences():
    route = respx.post(f"{BASE}/clients/cards/intents").mock(
        return_value=httpx.Response(400, json={"errors": ["The amount is over this card's limit."]}))
    f = _functions(card_id=CARD)
    args = {"merchant": "Staples", "amountCents": 100, "reason": "Paper"}
    assert await _run(f, "request_purchase", args) == "Couldn't ask to make a purchase: The amount is over this card's limit."
    assert "whole number of cents" in await _run(f, "request_purchase", {**args, "amountCents": 0})
    route.mock(return_value=httpx.Response(403, json={"errors": ["This card isn't bound to this key."]}))
    assert await _run(f, "request_purchase", args) == (
        "Payments aren't available right now. Tell the caller you can't pay at the moment.")
    respx.post(f"{BASE}/clients/cards/cards").mock(
        return_value=httpx.Response(200, json={"cards": [{"id": CARD}, {"id": VENDOR}]}))
    assert await _run(_functions(), "card_balance", {}) == (
        "Couldn't check a card’s balance: This key has more than one card: pass \"cardId\" (see list_payment_cards).")
