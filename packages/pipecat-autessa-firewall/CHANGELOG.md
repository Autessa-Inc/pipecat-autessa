# Changelog

All notable changes to this package are listed here. This project uses semantic versioning.

## 0.5.0 (unreleased)

The processor works with one firewall config for each agent. **You have to change:**

- Pass `firewall_id=` (or set `AUTESSA_FIREWALL_ID`): the ID of your external agent in Autessa. `policy_name` is gone. Without an ID the processor says so at the start, and every step is stopped.
- `verified_message` is gone. A caller's message never waits for them to verify any more: the next protected tool does.
- `timeout` is 30 seconds instead of 3, for a whole check with its second try, because a check with an AI review can take about 20. The caller hears silence meanwhile. With a client of your own, set it there.
- `fail_open=True` no longer covers a 408 or a 429: too many requests or new conversations stop the step. A call or a result that was held stays held when Autessa can't be reached.
- `redacted_text` never takes the place of a message, a reply or a tool's result any more. A reply that has to change comes from the agent's config (`REDACT`).
- The actions are called `MONITOR`, `REDACT` and `VERIFY_FIRST`, and the methods `AUTHENTICATOR_CODE` and `WORD_OF_THE_DAY`.
- A handler gets its arguments as a copy. Use `params.arguments`, never your own copy from elsewhere: something may have been taken out.

New:

- A tool call with a secret or a card number in it can run without it: the handler, the LLM's context and Pipecat's frames get the changed arguments.
- The caller gets more than one try to verify, can say "never mind", and the question ends after a while. What they say between two questions isn't passed on.
- Codes from the phone's keypad (`InputDTMFFrame`), which are in no transcript.
- `ask` and `question_text`, to ask in your own way or your own words.
- When Pipecat cancels a call because the caller answered, the model is told that it can make the same call again.
- A result over a limit waits in memory until the caller has verified. The handler doesn't run twice.
- `call_id`, `spoken` and `origin`, sent with every check. `tool_server` can be a dict with the server of each tool.
- The event `on_tool_run` gets how each protected call went: how verifying ended, why somebody can't verify, and until when they are locked out.
- Tools that were withheld come back when the agent's settings change, or when a list that couldn't be checked can be again.
- Needs `autessa-firewall` 0.5.

Fixed:

- Withholding one tool no longer drops the handlers of the others that were given as functions, and provider tools (`custom_tools`) can be withheld too.

## 0.2.1

- No code changes. Released together with the other packages in this repo.

## 0.2.0 (2026-12-16)

- Changed: the processor and `protect_tool` do what the firewall's answer says (the SDK's `decide()`). Anything they don't know stops the step, and so do a challenge or an approval on a reply, a tool result or tool definitions.
- Changed: after the caller's answer passes, the same message or tool call is checked again, once, and only the new answer counts.
- Changed: the bot asks a question only when there is a `subject_id` and the processor hears the caller. Without them the step is stopped.
- Changed: `session_id` must be a real conversation id of at least 8 characters. A placeholder raises a `ValidationError`. The SDK turns it into a signed session id, so the API key needs `AAF_SESSION_START`, or set `AUTESSA_SESSION_SECRET`.
- Changed: the texts come from the firewall. A stopped message leaves "[message removed by policy]" in the LLM's context.
- Changed: a protected call that waits for approval says so to the model, and the same call runs once it is approved.
- Changed: `fail_open` applies only when Autessa can't be reached or fails, not to an answer that isn't a verdict or a refused session.
- Changed: a voice check never makes the bot say anything. The firewall applies it at the next protected tool.
- Changed: later pieces of a challenged message are held with it and checked as one message after the answer passes.
- Changed: `on_blocked` fires whenever a step is stopped with nothing left to wait for.
- Added: `protect_tool` takes `tool_type`, `tool_gated` and `tool_disclosure`, and works as a decorator with them. `tool_server` is sent with protected calls and results.
- Added: a tool result goes to the model masked when the firewall masked personal data in it.
- Fixed: `voice=True`, and waiting for the end of the caller's answer, work when the speaking frames come from the user context aggregator after the processor (the usual layout).
- Fixed: a stopped message or a verification answer no longer makes Pipecat run the LLM as if the caller hadn't been understood. The bot could answer a second time and cut off its own reply.
- Fixed: the bot tells the caller the result of a tool call that waited for their answer. Before, Pipecat kept the caller's turn open and the result was not spoken until they said something else.
- Fixed: interim transcripts and translations of the caller's answer are not passed on.
- Removed: `on_duress`, `NOT_AVAILABLE`, `TOOL_RESULT_WITHHELD`, `approval_message`, `failed_challenge_message` and `tool_blocked_message`. For alerts, read the firewall's events from a separate job.

## 0.1.1

- No code changes. Released together with the other packages in this repo.

## 0.1.0

Initial release.

- Tools on the LLM's context are now checked in the usual layout (input processor before the user aggregator, output processor after the LLM): at start and before each turn, and when the context is sent back to the LLM after a tool result. Before, the context never passed either processor, so its tools were not checked at all.
- A tool the firewall withholds is now taken off the LLM's context, including a tool passed as `tools=`. Before, it was only listed in `withheld_tools` and the LLM was still offered it.
- A bot reply the firewall asks to verify (CHALLENGE at FINAL_RESPONSE) is no longer spoken: it is replaced with the policy's reply, else `blocked_message`, like a blocked reply. Before, it was spoken unchanged.
- `fail_open=True` now lets a message through only when Autessa can't be reached or answers unusably (connection error, timeout, server error, 408 or 429 after retries, unreadable answer). A key, permission, billing or request error (missing or malformed key, 401, 402, 403, 400, 422 and other 4xx) always fails closed, and the `ErrorFrame` says so. Before, `fail_open=True` let everything through when the key was wrong.

- `AutessaFirewallProcessor`: checks what callers say (USER_INPUT), what the bot says (FINAL_RESPONSE), the caller's voice (VOICE) and tool definitions (TOOL_DEFINITIONS).
- Withholds only the tools the firewall names; `without_tools()` and `processor.withheld_tools`.
- Challenges, approvals, duress events and the policy's `safe_reply`; monitor mode never blocks or withholds.
- `fail_open` and `timeout` for checks that can't be done.
- `processor.protect_tool(handler)`: opt-in, per function handler. Checks each call (TOOL_CALL) and its result (TOOL_RESULT); a stopped or withheld tool doesn't run, a challenge is asked by voice and the tool runs only if it passes, and on duress the tool doesn't run and the model gets "That isn't available right now." Handlers you don't wrap are never stopped.
- A duress answer to a message challenge sounds verified, but the message is not passed on: the bot says "That isn't available right now." For the rest of the session a challenge isn't asked again and a tool a duress challenge guarded never runs (up to 1000 sessions remembered).
- A caller's message challenged without a challenge id (so the challenge can't be asked or verified) is dropped like a blocked one: the bot says the policy's reply, else `blocked_message`, and the LLM never gets it. Before, it was passed on to the LLM.
- Needs Pipecat 1.15 or later (`pipecat-ai>=1.15,<2`); tested with v1.15.0 and v1.16.0.
