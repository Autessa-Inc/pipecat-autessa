# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""What the processor does with each action at each phase, written out by hand."""

from __future__ import annotations

import pytest

from autessa.firewall import UNCHECKED_CALL, UNCHECKED_RESULT
from autessa.firewall.testing import ScenarioServer
from pipecat_autessa_firewall import AutessaFirewallProcessor

BLOCKED_TOOL = "This can't be done."
VERIFY_TOOL = "This needs the person to verify who they are first. Tell them. Once they have verified, try the same call again."
REMOVED_RESULT = "Result removed by policy."
REPLY = "No, sorry."  # the processor's blocked_message: these answers carry no reply of their own
SEND = {
    "USER_INPUT": {"text": "Move $500 to my new account."},
    "FINAL_RESPONSE": {"text": "Your order ships tomorrow."},
    "TOOL_DEFINITIONS": {"tools": [{"name": "lookup_order", "server": "orders"}, {"name": "helper", "server": "orders"}]},
    "TOOL_CALL": {"toolName": "send_payment", "args": {"to": "acct-9"}},
    "TOOL_RESULT": {"toolName": "lookup_order", "result": {"status": "shipped"}},
    "VOICE": {},
}
PASSES = {
    "USER_INPUT": dict(passed_on=["Move $500 to my new account."], said=[]),
    "FINAL_RESPONSE": dict(reply="Your order ships tomorrow."),
    "TOOL_DEFINITIONS": dict(tools=["lookup_order", "helper"]),
    "TOOL_CALL": dict(ran=True, tool_result="done"),
    "TOOL_RESULT": dict(ran=True, tool_result={"status": "shipped"}),
    "VOICE": dict(said=[], errors=[]),
}
STOPS = {
    "USER_INPUT": dict(passed_on=[], said=[REPLY]),
    "FINAL_RESPONSE": dict(reply=REPLY),
    "TOOL_DEFINITIONS": dict(tools=[]),
    "TOOL_CALL": dict(ran=False, tool_result=BLOCKED_TOOL),
    "TOOL_RESULT": dict(ran=True, tool_result=REMOVED_RESULT),
}
STOPPING = ("REDACT", "VERIFY_FIRST", "WAIT_FOR_APPROVAL", "BLOCK", "FLAG", "SOMETHING_NEW")


#: A reply that goes out without a part of it isn't blocked.
QUIET = {("REDACT", "FINAL_RESPONSE")}


def expected(phase, action):
    if action in ("ALLOW", "MONITOR"):
        return PASSES[phase], []
    if phase == "TOOL_CALL" and action == "VERIFY_FIRST":
        return dict(ran=False, tool_result=VERIFY_TOOL), [phase]
    return STOPS[phase], [] if phase == "TOOL_DEFINITIONS" or (action, phase) in QUIET else [phase]


def answers_at(phase, *answers):
    return ScenarioServer([(200, a) for a in answers], match=lambda path, body: body.get("phase") == phase)


def check(seen, want):
    assert {k: getattr(seen, k) for k in want} == want


@pytest.mark.parametrize("action", ["ALLOW", "MONITOR", *STOPPING])
@pytest.mark.parametrize("phase", list(STOPS))
async def test_each_action_at_each_phase(play, phase, action):
    # Without instructions, the action decides.
    for enforced in (True, False):
        server = answers_at(phase, {"action": action, "enforced": enforced})
        seen = await play(server, {"phase": phase, **SEND[phase]}, blocked_message=REPLY)
        known = action not in ("FLAG", "SOMETHING_NEW")  # an unknown one stops even when it is only recorded
        want, stopped = expected(phase, action) if enforced or not known else (PASSES[phase], [])
        check(seen, want)
        assert seen.stopped == stopped
        assert [b["phase"] for b in server.inspected].count(phase) == 1
        assert all(b["subjectId"] == "member-1" for b in server.inspected)


async def test_the_texts_come_from_the_server(play):
    block = {"action": "BLOCK", "enforced": True, "safeReply": "Policy reply."}
    said = [{"type": "tombstone", "text": "[gone]"}, {"type": "replace", "text": "Instruction reply."}, {"type": "stop_turn"}]
    for answer, reply in ((block, "Policy reply."), ({"action": "BLOCK", "instructions": said}, "Instruction reply.")):
        seen = await play(answers_at("USER_INPUT", answer), {"phase": "USER_INPUT", **SEND["USER_INPUT"]}, blocked_message=REPLY)
        check(seen, dict(passed_on=[], said=[reply]))
    tool = {"action": "BLOCK", "instructions": [{"type": "synthetic_tool_result", "text": "Not today."}]}
    for phase in ("TOOL_CALL", "TOOL_RESULT"):
        assert (await play(answers_at(phase, tool), {"phase": phase, **SEND[phase]})).tool_result == "Not today."


async def test_a_contradiction_and_an_unknown_instruction_stop(play):
    for phase in ("USER_INPUT", "FINAL_RESPONSE", "TOOL_CALL", "TOOL_RESULT"):
        step = {"phase": phase, **SEND[phase]}
        passes = {"action": "BLOCK", "enforced": True, "instructions": [{"type": "pass"}]}
        check(await play(answers_at(phase, passes), step, blocked_message=REPLY), STOPS[phase])
        unknown = {"action": "ALLOW", "enforced": True, "instructions": [{"type": "teleport"}]}
        check(await play(answers_at(phase, unknown), step, blocked_message=REPLY), STOPS[phase])


async def test_only_the_named_tool_is_withheld(play):
    answer = {"action": "BLOCK", "enforced": True, "withheldTools": ["orders/helper"]}
    seen = await play(answers_at("TOOL_DEFINITIONS", answer), {"phase": "TOOL_DEFINITIONS", **SEND["TOOL_DEFINITIONS"]})
    assert seen.tools == ["lookup_order"]


# -- checks that fail ------------------------------------------------------------

UNCHECKED = {"TOOL_CALL": dict(tool_result=UNCHECKED_CALL), "TOOL_RESULT": dict(tool_result=UNCHECKED_RESULT)}
NEVER_OPEN = [
    (429, {}), (429, {"errorCode": "SESSION_RATE_LIMITED"}), (408, {}),
    (401, {"errorCode": "UNAUTHORIZED"}), (402, {}), (403, {"errorCode": "SESSION_INVALID"}), (404, {}), (400, {}),
    (503, {"errorCode": "SESSION_CHECK_UNAVAILABLE"}), (200, {"hello": "world"}), (200, {"errors": ["x"]}),
]


@pytest.mark.parametrize("phase", list(STOPS))
async def test_fail_open_is_only_for_an_outage(play, phase):
    step = {"phase": phase, **SEND[phase]}
    for status, body, opens in [(503, {}, True), (500, {}, True), *((s, b, False) for s, b in NEVER_OPEN)]:
        for fail_open in (True, False):
            server = ScenarioServer([(status, body)], match=lambda path, b: b.get("phase") == phase)
            seen = await play(server, step, fail_open=fail_open, blocked_message=REPLY)
            check(seen, PASSES[phase] if opens and fail_open else {**STOPS[phase], **UNCHECKED.get(phase, {})})
            assert any("check failed" in e for e in seen.errors)
            assert any("fail_open doesn't apply" in e for e in seen.errors) is (fail_open and not opens)


# -- conversations and tool settings ---------------------------------------------


@pytest.mark.parametrize("session_id", ["demo", "call-1", "", "x" * 1025])
def test_a_conversation_id_that_cannot_be_used_raises_at_set_up(session_id):
    with pytest.raises(Exception) as err:
        AutessaFirewallProcessor(api_key="k:s", session_id=session_id)
    assert err.value.code.startswith("CONVERSATION_ID_")


async def test_the_session_is_started_once_and_the_signed_id_is_sent(play):
    server = ScenarioServer()
    await play(server, {"phase": "USER_INPUT", **SEND["USER_INPUT"]}, session_id="call-abcdef", subject_id="m-7")
    starts = [b for p, b in server.calls if p.endswith("/session/start")]
    assert starts == [{"conversationId": "call-abcdef", "subjectId": "m-7"}]
    assert [(b["sessionId"], b["subjectId"]) for b in server.inspected] == [("aafs1.test.call-abcdef.m-7", "m-7")]
    signed = ScenarioServer()
    await play(signed, {"phase": "USER_INPUT", **SEND["USER_INPUT"]}, session_id="aafs1.test.signed.1.sig")
    assert [b["sessionId"] for b in signed.inspected] == ["aafs1.test.signed.1.sig"]
    assert not [p for p, _ in signed.calls if p.endswith("/session/start")]


async def test_tool_settings_are_sent_on_the_call_and_the_result(play):
    settings = {"toolType": "SEND_EMAIL", "toolGated": True, "toolDisclosure": {"sensitive": True}, "toolServer": "orders"}
    server = ScenarioServer()
    await play(server, {"phase": "TOOL_CALL", **SEND["TOOL_CALL"], **settings})
    assert [b["phase"] for b in server.inspected] == ["TOOL_CALL", "TOOL_RESULT"]
    assert all({k: b.get(k) for k in settings} == settings for b in server.inspected)
    server = ScenarioServer()
    await play(server, {"phase": "TOOL_CALL", **SEND["TOOL_CALL"]})
    assert all(not set(settings) & set(b) for b in server.inspected)


async def test_the_voice_never_stops_anything(play):
    for action in ("ALLOW", "VERIFY_FIRST", "BLOCK"):
        server = answers_at("VOICE", {"action": action, "enforced": True})
        seen = await play(server, {"phase": "VOICE"})
        assert (seen.said, seen.errors, seen.stopped) == ([], [], []) and len(server.inspected) == 1


async def test_who_and_where_the_person_is_goes_with_every_check(play):
    for phase, step in SEND.items():
        server = ScenarioServer()
        await play(server, {"phase": phase, **step}, call_id="call_1", origin={"country": "US"}, firewall_id="fw_other")
        assert server.inspected
        for body in server.inspected:
            assert (body["firewallId"], body["subjectId"], body["callId"]) == ("fw_other", "member-1", "call_1")
            assert body["origin"] == {"country": "US"} and body["voice"] is True
