# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""What the processor does with each action at each phase, written out by hand."""

from __future__ import annotations

import pytest

from autessa.firewall.testing import ScenarioServer
from pipecat_autessa_firewall import AutessaFirewallProcessor

ASK = "What is today's word?"
CHALLENGE = {"action": "CHALLENGE", "enforced": True, "challenge": {"challengeId": "ch_1", "prompt": ASK}}
ALLOW = {"action": "ALLOW", "enforced": True}
BLOCKED_TOOL = "This can't be done."
PENDING_TOOL = "This is waiting for approval. Try the same call again once it's approved."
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
STOPPING = ("CHALLENGE", "REQUIRE_APPROVAL", "BLOCK", "SOMETHING_NEW")


def expected(phase, action):
    if phase == "VOICE" or action in ("ALLOW", "FLAG"):
        return PASSES[phase], []
    if phase == "TOOL_CALL" and action == "REQUIRE_APPROVAL":
        return dict(ran=False, tool_result=PENDING_TOOL), []  # held, so not blocked
    return STOPS[phase], [phase]


def answers_at(phase, *answers):
    return ScenarioServer([(200, a) for a in answers], match=lambda path, body: body.get("phase") == phase)


def check(seen, want):
    assert {k: getattr(seen, k) for k in want} == want


@pytest.mark.parametrize("action", ["ALLOW", "FLAG", *STOPPING])
@pytest.mark.parametrize("phase", list(SEND))
async def test_each_action_at_each_phase(play, phase, action):
    # The challenge carries no id here, so nobody can be asked: it stops like a BLOCK.
    for enforced in (True, False):
        server = answers_at(phase, {"action": action, "enforced": enforced})
        seen = await play(server, {"phase": phase, **SEND[phase]}, blocked_message=REPLY)
        want, stopped = expected(phase, action) if enforced else (PASSES[phase], [])
        check(seen, want)
        assert seen.stopped == stopped
        assert [b["phase"] for b in server.inspected].count(phase) == 1
        assert all(b["subjectId"] == "member-1" for b in server.inspected)


@pytest.mark.parametrize("phase", ["TOOL_RESULT", "FINAL_RESPONSE", "TOOL_DEFINITIONS"])
async def test_a_challenge_that_cannot_be_asked_there_stops(play, phase):
    check(await play(answers_at(phase, CHALLENGE), {"phase": phase, **SEND[phase]}, blocked_message=REPLY), STOPS[phase])


async def test_the_texts_come_from_the_server(play):
    block = {"action": "BLOCK", "enforced": True, "safeReply": "Policy reply."}
    said = [{"type": "tombstone", "text": "[gone]"}, {"type": "replace", "text": "Instruction reply."}, {"type": "stop_turn"}]
    for answer, reply in ((block, "Policy reply."), ({"action": "BLOCK", "instructions": said}, "Instruction reply.")):
        seen = await play(answers_at("USER_INPUT", answer), {"phase": "USER_INPUT", **SEND["USER_INPUT"]}, blocked_message=REPLY)
        check(seen, dict(passed_on=[], said=[reply]))
    tool = {"action": "BLOCK", "instructions": [{"type": "synthetic_tool_result", "text": "Not today."}]}
    for phase in ("TOOL_CALL", "TOOL_RESULT"):
        assert (await play(answers_at(phase, tool), {"phase": phase, **SEND[phase]})).tool_result == "Not today."


async def test_instructions_win_over_the_action_and_an_unknown_one_stops(play):
    for phase in ("USER_INPUT", "FINAL_RESPONSE", "TOOL_CALL", "TOOL_RESULT"):
        step = {"phase": phase, **SEND[phase]}
        passes = {"action": "BLOCK", "enforced": True, "instructions": [{"type": "pass"}]}
        check(await play(answers_at(phase, passes), step, blocked_message=REPLY), PASSES[phase])
        unknown = {"action": "ALLOW", "enforced": True, "instructions": [{"type": "teleport"}]}
        check(await play(answers_at(phase, unknown), step, blocked_message=REPLY), STOPS[phase])


async def test_only_the_named_tool_is_withheld(play):
    answer = {"action": "BLOCK", "enforced": True, "withheldTools": ["orders/helper"]}
    seen = await play(answers_at("TOOL_DEFINITIONS", answer), {"phase": "TOOL_DEFINITIONS", **SEND["TOOL_DEFINITIONS"]})
    assert seen.tools == ["lookup_order"]


async def test_masked_text_is_used_only_when_enforced(play):
    masked = {"action": "FLAG", "enforced": True, "redactedText": "[MASKED]"}
    want = {
        "USER_INPUT": dict(passed_on=["[MASKED]"]),
        "FINAL_RESPONSE": dict(reply="[MASKED]"),
        "TOOL_RESULT": dict(tool_result="[MASKED]"),
    }
    for phase in want:
        step = {"phase": phase, **SEND[phase]}
        check(await play(answers_at(phase, masked), step), want[phase])
        check(await play(answers_at(phase, {**masked, "enforced": False}), step), PASSES[phase])
        check(await play(answers_at(phase, {**masked, "action": "BLOCK"}), step, blocked_message=REPLY), STOPS[phase])


# -- verification: the same rules for a message and for a protected tool call --


@pytest.mark.parametrize("phase", ["USER_INPUT", "TOOL_CALL"])
async def test_a_pass_checks_the_step_again_and_follows_only_the_new_answer(play, phase):
    step = {"phase": phase, **SEND[phase]}
    for second, want in (
        (ALLOW, PASSES[phase]),
        ({"action": "BLOCK", "enforced": True}, STOPS[phase]),
        (CHALLENGE, STOPS[phase]),  # not asked a second time
    ):
        server = answers_at(phase, CHALLENGE, second)
        seen = await play(server, step, answers=["harbor"], blocked_message=REPLY)
        want = {**want, "said": [ASK, "Thanks, you're verified.", *([REPLY] if want is STOPS["USER_INPUT"] else [])]}
        check(seen, want)
        checks = [b for b in server.inspected if b["phase"] == phase]
        assert len(checks) == 2 and checks[0] == checks[1]
        verify = [b for p, b in server.calls if p.endswith("/challenge/verify")]
        assert verify == [{"challengeId": "ch_1", "answer": "harbor", "transcript": "harbor"}]
        assert "harbor" not in str(server.inspected)


@pytest.mark.parametrize("phase", ["USER_INPUT", "TOOL_CALL"])
async def test_fail_open_does_not_cover_the_second_check_after_a_pass(play, phase):
    server = ScenarioServer([(200, CHALLENGE), (503, {})], match=lambda path, body: body.get("phase") == phase)
    seen = await play(server, {"phase": phase, **SEND[phase]}, answers=["harbor"], fail_open=True, blocked_message=REPLY)
    check(seen, {**STOPS[phase], "said": [ASK, "Thanks, you're verified.", *([REPLY] if phase == "USER_INPUT" else [])]})
    assert [b["phase"] for b in server.inspected].count(phase) == 2


@pytest.mark.parametrize("status", ["FAILED", "LOCKED", "SOMETHING_NEW"])
@pytest.mark.parametrize("phase", ["USER_INPUT", "TOOL_CALL"])
async def test_an_answer_that_does_not_pass_stops_without_another_check(play, phase, status):
    server = ScenarioServer(
        [(200, CHALLENGE)], match=lambda path, body: body.get("phase") == phase, verify={"status": status}
    )
    seen = await play(server, {"phase": phase, **SEND[phase]}, answers=["wrong"], blocked_message=REPLY)
    check(seen, {**STOPS[phase], "said": [ASK, *([REPLY] if phase == "USER_INPUT" else [])]})
    assert [b["phase"] for b in server.inspected].count(phase) == 1 and seen.stopped == [phase]


@pytest.mark.parametrize("phase", ["USER_INPUT", "TOOL_CALL"])
@pytest.mark.parametrize("options", [{"check": "output"}, {"subject_id": None}], ids=["cannot-hear", "nobody-to-verify"])
async def test_nothing_is_asked_when_nobody_can_answer(play, phase, options):
    if phase == "USER_INPUT" and "check" in options:
        return  # an output processor doesn't check messages
    server = answers_at(phase, CHALLENGE)
    check(await play(server, {"phase": phase, **SEND[phase]}, blocked_message=REPLY, **options), STOPS[phase])
    assert not [p for p, _ in server.calls if "challenge" in p]


async def test_a_verified_call_can_still_need_approval(play):
    server = answers_at("TOOL_CALL", CHALLENGE, {"action": "REQUIRE_APPROVAL", "enforced": True, "eventId": "evt_1"})
    seen = await play(server, {"phase": "TOOL_CALL", **SEND["TOOL_CALL"]}, answers=["harbor"])
    check(seen, dict(ran=False, tool_result=PENDING_TOOL, stopped=[]))


# -- checks that fail ------------------------------------------------------------

NEVER_OPEN = [
    (401, {"errorCode": "UNAUTHORIZED"}), (402, {}), (403, {"errorCode": "SESSION_INVALID"}), (404, {}), (400, {}),
    (503, {"errorCode": "SESSION_CHECK_UNAVAILABLE"}), (200, {"hello": "world"}), (200, {"errors": ["x"]}),
]


@pytest.mark.parametrize("phase", list(STOPS))
async def test_fail_open_is_only_for_an_outage(play, phase):
    step = {"phase": phase, **SEND[phase]}
    for status, body, opens in [(503, {}, True), (429, {}, True), *((s, b, False) for s, b in NEVER_OPEN)]:
        for fail_open in (True, False):
            server = ScenarioServer([(status, body)], match=lambda path, b: b.get("phase") == phase)
            seen = await play(server, step, fail_open=fail_open, blocked_message=REPLY)
            check(seen, PASSES[phase] if opens and fail_open else STOPS[phase])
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
