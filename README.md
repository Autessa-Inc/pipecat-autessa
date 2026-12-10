# pipecat-autessa

Voice bots get prompt-injected, hear card numbers, and are hard to check call by call. For teams
building on [Pipecat](https://github.com/pipecat-ai/pipecat): a firewall for your voice bot, call
redaction, call grading, Autessa phone numbers, and Agent Cards so your bot can ask to pay.

```python
from pipecat_autessa_evals import AutessaCallGrader
from pipecat_autessa_firewall import AutessaFirewallProcessor
from pipecat_autessa_redact import AutessaRedactionProcessor

check_user = AutessaFirewallProcessor(check="input")    # pipecat-autessa-firewall
grader = AutessaCallGrader(agent_instructions=PROMPT)   # pipecat-autessa-evals
pipeline = Pipeline([transport.input(), stt, check_user, grader.user(), aggregators.user(), llm,
                     grader, tts, transport.output(), AutessaRedactionProcessor(),  # pipecat-autessa-redact
                     aggregators.assistant()])
```

> Early release (0.x): APIs may change before 1.0. Not on PyPI yet: install from GitHub as shown below.

**Docs:** https://docs.autessa.com | **Get an API key:** https://builder.autessa.com/get-api-key | See your credits and limits in [Usage & limits](https://builder.autessa.com/company/usage).

| Package | What it does |
|---|---|
| [`pipecat-autessa-firewall`](packages/pipecat-autessa-firewall) | `AutessaFirewallProcessor`: checks what callers say and what your bot says, plus cloned voices and tool definitions. It checks tool calls and tool results only for handlers you wrap with `protect_tool` ([what it checks](packages/pipecat-autessa-firewall#pipecat-autessa-firewall)). |
| [`pipecat-autessa-redact`](packages/pipecat-autessa-redact) | `AutessaRedactionProcessor`: records both sides and redacts card numbers and other sensitive data from the full call. |
| [`pipecat-autessa-evals`](packages/pipecat-autessa-evals) | `AutessaCallGrader`: collects the call's transcript and grades it against your bot's instructions when the call ends; `grade_transcript()` for transcripts you already have. |
| [`pipecat-autessa-cards`](packages/pipecat-autessa-cards) | `AutessaCardFunctions`: function calls that let your bot ask to buy, subscribe or pay a bill, wait for a person's approval, and hear short results. Never a card number. |
| [`pipecat-autessa-phone`](packages/pipecat-autessa-phone) | `AutessaPhoneTransport`: answers an Autessa phone number with your Pipecat bot. |

Each package stands alone. Needs Pipecat 1.15 or later; tested with v1.15.0 and v1.16.0. Maintained by Autessa.

## Quickstart

1. **Install** the one you need:

   Today, install from GitHub, Autessa packages first. The repos are private for now, so you need read access to them. Sign in first: `gh auth login`, then `gh auth setup-git`.

   ```bash
   pip install "autessa-core @ git+https://github.com/Autessa-Inc/autessa-python@ee1d934b1b671804c17448053ea91095f0481833#subdirectory=packages/autessa-core"
   pip install "autessa-firewall @ git+https://github.com/Autessa-Inc/autessa-python@ee1d934b1b671804c17448053ea91095f0481833#subdirectory=packages/autessa-firewall"
   pip install "pipecat-autessa-firewall @ git+https://github.com/Autessa-Inc/pipecat-autessa#subdirectory=packages/pipecat-autessa-firewall"
   ```

   After release: `pip install pipecat-autessa-firewall`

2. **Set your key:**

   ```bash
   export AUTESSA_API_KEY="<keyId>:<secret>"
   ```

   On Windows (PowerShell):

   ```powershell
   $env:AUTESSA_API_KEY = "<keyId>:<secret>"
   ```

3. **Add it to your pipeline:**

   ```python
   from pipecat_autessa_firewall import AutessaFirewallProcessor

   # A session id your server makes for each call, and your stable id for the caller.
   check_user = AutessaFirewallProcessor(session_id=call_id, subject_id=caller_id, check="input")

   @check_user.event_handler("on_blocked")
   async def on_blocked(processor, phase, result):
       print("Blocked", phase, result.reasons)

   pipeline = Pipeline([transport.input(), stt, check_user, aggregators.user(), llm,
                        tts, transport.output(), aggregators.assistant()])
   ```

   Output, when a caller tries a prompt injection and your policy enforces:

   ```
   Blocked USER_INPUT ['PROMPT_INJECTION']
   ```

   **Monitor mode first.** A new account's default policy only records what it finds: every check
   shows up in AI Application Firewall, but nothing is blocked and `on_blocked` doesn't fire. To
   block, set a policy to Enforce and add a rule in AI Application Firewall, then pass its name:
   `AutessaFirewallProcessor(check="input", policy_name="voice-bot")`.

### Grade each call

```python
from pipecat_autessa_evals import AutessaCallGrader

grader = AutessaCallGrader(
    agent_instructions="You book dental cleanings.",
    expected_outcome="The caller has a confirmed cleaning appointment.",
    on_result=lambda result: print("Passed:", result.passed),
)
pipeline = Pipeline([transport.input(), stt, grader.user(), aggregators.user(), llm,
                     grader, tts, transport.output(), aggregators.assistant()])
```

`grader.user()` goes before the user aggregator (which consumes transcriptions) and `grader` after the LLM.
When the call ends, the `EndFrame` goes on at once and the transcript is graded in the background;
the result comes to `on_result`:

```
Passed: True
```

Each package README has its own quickstart, options and a single-file example.
Examples use Claude for the LLM and local speech models (Whisper, Kokoro).

## Develop

```bash
pip install uv
uv venv && uv pip install -e packages/pipecat-autessa-firewall -e packages/pipecat-autessa-redact \
  -e packages/pipecat-autessa-phone -e packages/pipecat-autessa-evals -e packages/pipecat-autessa-cards \
  pytest pytest-asyncio respx
uv run pytest
```

On Windows (PowerShell):

```powershell
pip install uv
uv venv
uv pip install -e packages\pipecat-autessa-firewall -e packages\pipecat-autessa-redact `
  -e packages\pipecat-autessa-phone -e packages\pipecat-autessa-evals -e packages\pipecat-autessa-cards `
  pytest pytest-asyncio respx
uv run pytest
```

Tests use fakes and mocked HTTP. They need no key and make no calls.

## License

Apache License 2.0. See [LICENSE](LICENSE).
