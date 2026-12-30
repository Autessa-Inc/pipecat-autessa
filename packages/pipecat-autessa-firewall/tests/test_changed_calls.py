# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A call that runs with other arguments than the model sent, and results in every way a handler can give them."""

from __future__ import annotations

import asyncio
import json

import pytest
from talking import turn
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.frames.frames import FunctionCallResultProperties
from pipecat.processors.aggregators.llm_context import LLMContext

from autessa.firewall import RESULT_NOT_KEPT
from autessa.firewall.testing import DOWN, says

SECRET, CLEAN = "sk-live-ORIGINAL", "[REDACTED API key]"
ARGS = {"to": "bob", "body": {"note": f"key {SECRET}", "items": [{"v": SECRET}]}}
CHANGED = {"to": "bob", "body": {"note": f"key {CLEAN}", "items": [{"v": CLEAN}]}}
REDACT = says({"action": "REDACT", "reasons": ["SECRET_IN_ARGS"], "args": CHANGED})
OK = says("ALLOW")


def args_of(bot, phase):
    return [b["args"] for b in bot.server.inspected if b["phase"] == phase]


@pytest.mark.parametrize("cancel_on_interruption", [True, False])
@pytest.mark.parametrize("slow", [0.0, 0.2])
async def test_the_original_arguments_are_gone(bot, slow, cancel_on_interruption):
    got = []

    async def send(params):
        got.append(json.loads(json.dumps(params.arguments)))
        await asyncio.sleep(slow)
        params.arguments.clear()  # a tool can change what it gets
        await params.result_callback("sent")

    b = bot([[("send", ARGS)]], {"send": send}, REDACT, cancel_on_interruption=cancel_on_interruption)
    await b.play(turn("Send it."))
    assert got == [CHANGED] and "sent" in b.outputs[-1]
    assert args_of(b, "TOOL_CALL") == [ARGS]
    assert args_of(b, "TOOL_RESULT") == [CHANGED] and b.runs[0][1].args == CHANGED
    b.nowhere(SECRET)
    (call,) = [c for m in b.context.messages for c in m.get("tool_calls") or []]
    assert json.loads(call["function"]["arguments"]) == CHANGED
    assert CLEAN in b.llm.seen[-1]


async def test_only_the_changed_call_of_several_changes(bot):
    got = []

    async def send(params):
        got.append(dict(params.arguments))
        await params.result_callback("sent")

    def by_args(path, body):
        answer = REDACT if SECRET in str(body["args"]) else says("BLOCK") if body["args"]["to"] == "eve" else OK
        return answer(path, body)

    small, evil = {"to": "ann"}, {"to": "eve"}
    b = bot([[("send", ARGS), ("send", small), ("send", evil)]], {"send": send}, *[by_args] * 5)
    await b.play(turn("Send them."))
    assert sorted(got, key=str) == sorted([CHANGED, small], key=str)
    b.nowhere(SECRET)


async def test_a_changed_call_whose_result_waits_is_answered_without_running_again(bot):
    ran = []

    async def send(params):
        ran.append(1)
        await params.result_callback({"rows": 3})

    steps = [[("send", ARGS)], "They have to verify.", [("send", ARGS)]]
    b = bot(steps, {"send": send}, REDACT, says("VERIFY_FIRST DISCLOSURE_LIMIT"), REDACT, OK, ask=lambda q: None)
    await b.play(turn("Send it."), turn("I have verified."))
    assert ran == [1] and [(r.ran, r.waits, r.result) for _, r in b.runs] == [(True, True, None), (False, False, {"rows": 3})]
    b.nowhere(SECRET)


async def test_a_report_on_the_way_and_the_result_are_both_checked(bot):
    async def work(params):
        await params.result_callback("halfway: 4111", properties=FunctionCallResultProperties(is_final=False))
        await params.result_callback("done: 4111")

    def by_result(path, body):
        return says("BLOCK" if "4111" in str(body.get("result")) else "ALLOW")(path, body)

    b = bot([[("work", {})]], {"work": work}, *[by_result] * 3)
    await b.play(turn("Work."))
    assert [b2["phase"] for b2 in b.server.inspected if b2["phase"].startswith("TOOL_")] == ["TOOL_CALL", "TOOL_RESULT", "TOOL_RESULT"]
    assert str(b.context.messages).count("Result removed by policy.") == 2
    b.nowhere("4111")


async def test_the_model_gets_the_result_before_the_handler_ends(bot):
    order = []

    async def work(params):
        await params.result_callback("early")
        order.append(len(b.outputs))
        await asyncio.sleep(0.1)
        order.append("ended")

    b = bot([[("work", {})]], {"work": work})
    await b.play(turn("Work."))
    assert order[-1] == "ended" and "early" in b.outputs[-1]


@pytest.mark.parametrize("answer,shown,waits", [
    (OK, "late", False), (says("BLOCK"), "Result removed by policy.", False),
    (says("VERIFY_FIRST DISCLOSURE_LIMIT"), "This result can't be used yet", True), (DOWN, "can't be checked right now", True),
], ids=["ok", "blocked", "waits", "down"])
async def test_a_result_that_comes_after_the_handler_has_ended(bot, answer, shown, waits):
    ran, later = [], []

    async def work(params):
        ran.append(1)

        async def give():
            await asyncio.sleep(0.1)
            await params.result_callback("late")

        later.append(asyncio.create_task(give()))

    b = bot([[("work", {})], "ok", [("work", {})]], {"work": work}, OK, answer, OK, OK)
    await b.play(turn("Work."), turn("Again."))
    first = next(o for o in b.outputs if "started" not in o)
    assert shown in first
    assert ran == ([1] if waits else [1, 1])  # the same call gets the result that waits


async def test_a_late_result_that_is_too_large_to_wait_says_so(bot):
    async def work(params):
        async def give():
            await asyncio.sleep(0.1)
            await params.result_callback("x" * 500_001)

        work.later = asyncio.create_task(give())

    b = bot([[("work", {})]], {"work": work}, OK, says("VERIFY_FIRST DISCLOSURE_LIMIT"))
    await b.play(turn("Work."))
    assert RESULT_NOT_KEPT in next(o for o in b.outputs if "started" not in o)


async def test_what_a_handler_raises_goes_to_pipecat(bot):
    async def broken(params):
        raise ValueError("no database")

    b = bot([[("broken", {})]], {"broken": broken})
    await b.play(turn("Go."))
    assert args_of(b, "TOOL_RESULT") == [] and "no database" not in b.llm.seen[-1] and len(b.llm.seen) == 2


async def test_a_withheld_tool_comes_back_when_the_settings_change(bot):
    def tools():
        schemas = [FunctionSchema(name=n, description="d", properties={}, required=[]) for n in ("pay", "look_up")]
        return LLMContext(tools=ToolsSchema(standard_tools=schemas))

    def at(version, **more):
        return says({"action": "ALLOW", "fields": {"configVersion": version}, **more})

    phases = ("TOOL_DEFINITIONS", "USER_INPUT")
    some = at(1, action="BLOCK", withheld=["pay"])
    b = bot([], {}, some, at(1), at(2), at(2), at(2), phases=phases, context=tools())
    await b.play(turn("Hello."), turn("Hello again."), turn("And again."))
    assert b.llm.offered == [["look_up"], ["look_up"], ["pay", "look_up"]] and b.proc.withheld_tools == set()

    # A list that couldn't be checked offers nothing, and is checked again before the next turn.
    b = bot([], {}, DOWN, DOWN, at(1), at(1), phases=["TOOL_DEFINITIONS"], context=tools())
    await b.play(turn("Hello."), turn("Hello again."))
    assert b.llm.offered == [[], ["pay", "look_up"]]
