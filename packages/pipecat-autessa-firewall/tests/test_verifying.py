# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A protected tool that waits for the caller to verify, with Pipecat's own context and tool calls."""

from __future__ import annotations

import pytest
from talking import interrupting, keys, says_words, turn
from loguru import logger
from pipecat.frames.frames import InterimTranscriptionFrame, UserStartedSpeakingFrame, UserStoppedSpeakingFrame
from pipecat.processors.aggregators.dtmf_aggregator import DTMFAggregator
from pipecat.tests.utils import SleepFrame

from autessa.firewall import UNCHECKED_CALL, VerifyAnswer
from autessa.firewall import _verification as sdk
from autessa.firewall.testing import DOWN, says

ASK = says("VERIFY_FIRST AUTH_REQUIRED")
OK = says("ALLOW")
FAILED = {"status": "FAILED", "attemptsLeft": 1}
QUESTION = "What is the word of the day?"
TELL_THEM = "This needs the person to verify who they are first. Tell them."
PAY = [("pay", {"to": "bob"})]


@pytest.fixture
def ran():
    return []


@pytest.fixture
def pay(ran):
    async def pay(params):
        ran.append(params.arguments["to"])
        await params.result_callback(f"paid {params.arguments['to']}")

    return {"pay": pay}


async def test_the_answer_goes_only_to_verify_and_the_same_call_runs(bot, pay, ran):
    b = bot([PAY], pay, ASK)
    answer = [
        UserStartedSpeakingFrame(), InterimTranscriptionFrame(text="the word", user_id="caller", timestamp="t"),
        says_words("the word is"), says_words("harbor"), UserStoppedSpeakingFrame(), SleepFrame(0.5),
    ]  # speech to text can send one answer in pieces
    await b.play(turn("Pay Bob."), answer)
    assert ran == ["bob"] and "paid bob" in b.outputs[-1] and b.said == [QUESTION]
    (sent,) = b.server.verified
    assert (sent["answer"], sent["transcript"]) == ("the word is harbor",) * 2
    assert [s for s in b.server.sends if s.startswith("TOOL_") or s == "verify"] == ["TOOL_CALL", "verify", "TOOL_CALL", "TOOL_RESULT"]
    b.nowhere("harbor")
    b.nowhere("the word")
    ((name, run),) = b.runs
    assert (name, run.ok, run.verification, run.result) == ("pay", True, "PASSED", "paid bob")


async def test_a_wrong_answer_is_asked_again(bot, pay, ran):
    b = bot([PAY], pay, ASK, verify=[FAILED])
    await b.play(turn("Pay Bob."), turn("anchor"), turn("harbor"))
    assert b.said == [QUESTION, f"That didn't match. {QUESTION}"] and ran == ["bob"]
    b.nowhere("anchor")
    b.nowhere("harbor")


async def test_never_mind_sends_nothing(bot, pay, ran):
    b = bot([PAY], pay, ASK)
    await b.play(turn("Pay Bob."), turn("Never mind."), turn("Where is my order?"))
    assert ran == [] and b.server.verified == []
    assert "they chose not to" in b.outputs[-1]  # so the model doesn't ask again at once
    assert b.runs[0][1].verification == "DECLINED" and b.blocked == ["TOOL_CALL"]
    assert "Where is my order?" in b.llm.seen[-1] and "Never mind" not in b.llm.seen[-1]


async def test_nobody_answers_in_time(bot, pay, ran, monkeypatch):
    monkeypatch.setattr(sdk, "MIN_WAIT", 0.2)
    monkeypatch.setattr(sdk, "MAX_WAIT", 0.2)
    b = bot([PAY], pay, ASK)
    await b.play(turn("Pay Bob."), turn("Where is my order?"))
    assert ran == [] and TELL_THEM in b.outputs[-1] and b.runs[0][1].verification == "EXPIRED"
    assert "Where is my order?" in b.llm.seen[-1] and b.server.verified == []


async def test_a_code_still_being_said_when_the_time_is_over_is_not_passed_on(bot, pay, ran, monkeypatch):
    monkeypatch.setattr(sdk, "MIN_WAIT", 0.4)
    monkeypatch.setattr(sdk, "MAX_WAIT", 0.4)
    b = bot([PAY], pay, ASK)
    late = [UserStartedSpeakingFrame(), says_words("one two"), SleepFrame(0.6), says_words("three four"),
            UserStoppedSpeakingFrame(), SleepFrame(0.5)]
    await b.play(turn("Pay Bob.", 0.2), late, turn("Where is my order?"))
    assert b.runs[0][1].verification == "EXPIRED" and ran == [] and b.server.verified == []
    b.nowhere("one two")
    b.nowhere("three four")
    assert "Where is my order?" in b.llm.seen[-1]


async def test_a_lockout_says_until_when(bot, pay, ran):
    locked = says({"action": "BLOCK", "reasons": ["AUTH_LOCKED"], "cantVerify": "LOCKED_OUT"})
    b = bot([PAY], pay, ASK, locked, verify=[{"status": "LOCKED"}])
    await b.play(turn("Pay Bob."), turn("anchor"))
    run = b.runs[0][1]
    assert ran == [] and (run.verification, run.cant_verify.code) == ("LOCKED_OUT", "LOCKED_OUT") and run.cant_verify.until


async def test_a_pass_alone_never_runs_the_tool_and_nobody_is_told_they_passed(bot, pay, ran):
    b = bot([PAY], pay, ASK, says("BLOCK DURESS"))
    await b.play(turn("Pay Bob."), turn("harbor"))
    assert ran == [] and "This can't be done." in b.outputs[-1] and b.said == [QUESTION]


async def test_a_second_check_that_cannot_be_made_stops_the_call_even_when_failing_open(bot, pay, ran):
    b = bot([PAY], pay, ASK, DOWN, fail_open=True)
    await b.play(turn("Pay Bob."), turn("harbor"))
    assert ran == [] and UNCHECKED_CALL in b.outputs[-1] and b.runs[0][1].error.code == "STEP_STILL_HELD"
    assert any("fail_open doesn't apply" in e for e in b.errors)


async def test_two_calls_side_by_side_ask_once(bot, pay, ran):
    b = bot([[("pay", {"to": "bob"}), ("pay", {"to": "ann"})]], pay, ASK, ASK)
    await b.play(turn("Pay both."), turn("harbor"))
    assert sorted(ran) == ["ann", "bob"] and len(b.server.verified) == 1 and b.said == [QUESTION]


async def test_the_conversation_ends_while_asked(bot, pay, ran):
    b = bot([PAY], pay, ASK)
    await b.play(turn("Pay Bob.", 0.2))
    assert ran == [] and b.server.verified == [] and b.said == [QUESTION]


async def test_a_call_that_speaking_cancels_never_runs_and_the_model_can_make_it_again(bot, pay, ran):
    # Pipecat's default: the caller's answer cancels the call that asked for it.
    b = bot([PAY, PAY], pay, ASK, OK, OK, cancel_on_interruption=True)
    await b.play(turn("Pay Bob."), interrupting("harbor", 1.0))
    (sent,) = b.server.verified
    assert sent["answer"] == "harbor" and ran == ["bob"]
    b.nowhere("harbor")
    assert "has answered the verification question" in b.llm.seen[1]


async def test_never_mind_to_a_call_that_was_cancelled(bot, pay, ran):
    b = bot([PAY, "Alright."], pay, ASK, cancel_on_interruption=True)
    await b.play(turn("Pay Bob."), interrupting("never mind", 1.0))
    assert ran == [] and b.server.verified == [] and "doesn't want to verify" in b.llm.seen[1]


async def test_an_error_about_a_cancelled_calls_answer_has_only_its_kind(bot, pay):
    b = bot([PAY], pay, ASK, cancel_on_interruption=True)

    async def broken(challenge, answer, **_):
        raise ValueError(f"bad answer: {answer}")

    b.firewall.handle_challenge = broken
    await b.play(turn("Pay Bob."), interrupting("harbor"))
    assert "Autessa verification failed: ValueError" in b.errors and "harbor" not in str(b.errors)


async def test_an_answer_that_cannot_be_checked_is_not_in_our_errors(bot, pay, ran):
    b = bot([PAY], pay, ASK)

    async def broken(challenge, answer, **_):
        raise ValueError(f"bad answer: {answer}")

    b.firewall.handle_challenge = broken
    await b.play(turn("Pay Bob."), turn("harbor"))
    assert ran == [] and b.errors and "harbor" not in str(b.errors)


# -- the keypad --


@pytest.mark.parametrize("pressed", ["123456#", "99*123456#", "123456"], ids=["hash", "start again", "pause"])
async def test_a_code_from_the_keypad_is_in_no_transcript_context_or_log(bot, pay, ran, pressed):
    lines = []
    sink = logger.add(lines.append, level="DEBUG")
    try:
        b = bot([PAY], pay, ASK)
        await b.play(turn("Pay Bob."), keys(pressed), SleepFrame(0.6))
    finally:
        logger.remove(sink)
    (sent,) = b.server.verified
    assert sent["answer"] == "123456" and "transcript" not in sent and ran == ["bob"]
    b.nowhere("123456")
    assert "123456" not in "".join(lines)


async def test_six_digits_are_enough_for_an_authenticator_code(bot, pay, ran, monkeypatch):
    monkeypatch.setattr("pipecat_autessa_firewall.processor.KEYPAD_PAUSE", 60)
    code = {"challengeId": "ch_1", "methods": ["AUTHENTICATOR_CODE"], "prompt": "Your code?"}
    b = bot([PAY], pay, says({"action": "VERIFY_FIRST", "fields": {"challenge": code}}))
    await b.play(turn("Pay Bob."), keys("123456"), SleepFrame(0.5))
    assert b.server.verified[0]["answer"] == "123456" and ran == ["bob"]


@pytest.mark.parametrize("pressed", ["123456#", "123456"], ids=["at once", "after a pause"])
async def test_the_transcript_pipecat_makes_of_the_keys_is_kept_back(bot, pay, ran, pressed):
    b = bot([PAY], pay, ASK, before=[DTMFAggregator(timeout=0.5)])
    await b.play(turn("Pay Bob."), keys(pressed), SleepFrame(1.2), turn("Where is my order?"))
    assert [v["answer"] for v in b.server.verified] == ["123456"] and ran == ["bob"]
    b.nowhere("123456")
    assert "Where is my order?" in b.llm.seen[-1]


async def test_keys_go_on_as_usual_when_nothing_is_asked(bot, pay):
    b = bot([], pay, before=[DTMFAggregator(timeout=0.1)])
    await b.play(keys("12#"), SleepFrame(0.5))
    assert "DTMF: 12#" in b.llm.seen[0]


# -- other ways to ask --


async def test_the_app_can_ask_its_own_way(bot, pay, ran):
    questions = []

    async def ask(question):
        questions.append((question.tool_name, question.attempts_left, question.again))
        return VerifyAnswer("harbor", spoken=False)

    b = bot([PAY], pay, ASK, verify=[FAILED], ask=ask)
    await b.play(turn("Pay Bob."))
    assert ran == ["bob"] and b.said == [] and questions == [("pay", 2, None), ("pay", 1, "WRONG_ANSWER")]


async def test_a_question_in_the_apps_own_words(bot, pay, ran):
    b = bot([PAY], pay, ASK, question_text=lambda q: f"The word? {q.attempts_left} left")
    await b.play(turn("Pay Bob."), turn("harbor"))
    assert b.said == ["The word? 2 left"] and ran == ["bob"]


async def test_a_result_waits_for_the_caller_and_the_tool_runs_once(bot, pay, ran):
    b = bot([PAY, "Please verify.", PAY], pay, OK, says("VERIFY_FIRST DISCLOSURE_LIMIT"), OK, OK)
    await b.play(turn("Pay Bob."), turn("never mind"), turn("Do it again."))
    assert ran == ["bob"]
    assert [(r.ran, r.waits, r.ok) for _, r in b.runs] == [(True, True, False), (False, False, True)]
    assert "paid bob" in b.outputs[-1]
