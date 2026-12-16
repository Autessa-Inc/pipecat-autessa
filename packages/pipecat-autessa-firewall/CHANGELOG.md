# Changelog

All notable changes to this package are listed here. This project uses semantic versioning.

## 0.1.1 (unreleased)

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
