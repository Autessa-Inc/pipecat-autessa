# pipecat-autessa-evals

Autessa evals for [Pipecat](https://github.com/pipecat-ai/pipecat).
It grades each finished call against what your bot is meant to do.

```python
from pipecat_autessa_evals import AutessaCallGrader

grader = AutessaCallGrader(agent_instructions="You book dental cleanings.", on_result=print)
pipeline = Pipeline([transport.input(), stt, grader.user(), aggregators.user(), llm,
                     grader, tts, transport.output(), aggregators.assistant()])
```

> Early release (0.x): APIs may change before 1.0.

Needs Pipecat 1.15 or later; tested with v1.15.0 and v1.16.0. Maintained by Autessa.

## Quickstart

1. **Install:**

   Today, install from GitHub, Autessa packages first. The repos are private for now, so you need read access to them. Sign in first: `gh auth login`, then `gh auth setup-git`.

   ```bash
   pip install "autessa-core @ git+https://github.com/Autessa-Inc/autessa-python@ee1d934b1b671804c17448053ea91095f0481833#subdirectory=packages/autessa-core"
   pip install "autessa-evals @ git+https://github.com/Autessa-Inc/autessa-python@ee1d934b1b671804c17448053ea91095f0481833#subdirectory=packages/autessa-evals"
   pip install "pipecat-autessa-evals @ git+https://github.com/Autessa-Inc/pipecat-autessa#subdirectory=packages/pipecat-autessa-evals"
   ```

   After release: `pip install pipecat-autessa-evals`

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
   from pipecat_autessa_evals import AutessaCallGrader

   grader = AutessaCallGrader(
       agent_instructions="You book dental cleanings. Ask for a day and time, then confirm it.",
       expected_outcome="The caller has a confirmed cleaning appointment.",
       external_id="call-1",
   )

   @grader.event_handler("on_grade_result")
   async def on_grade_result(processor, result):
       print("Passed:", result.passed, result.grade.expected_outcome_verdict.rating)

   pipeline = Pipeline([transport.input(), stt, grader.user(), aggregators.user(), llm,
                        grader, tts, transport.output(), aggregators.assistant()])
   ```

   When the bot books the cleaning and the call ends, the output is:

   ```
   Passed: True MET
   ```

## What it does

| Part | Where | What it collects |
|---|---|---|
| `grader.user()` | After speech to text, before the user aggregator (which consumes transcriptions). | Each final `TranscriptionFrame` as a `USER` turn. |
| `grader` | After the LLM (after an output firewall, if you have one). | The LLM's text for each response, and anything spoken with `TTSSpeakFrame`, as `ASSISTANT` turns. |

Every frame passes through unchanged and nothing is delayed during the call.
Back-to-back pieces from the same side are joined into one turn. A reply cut off by an interruption is kept as far as the LLM got.

When the call ends:

- The `EndFrame` (or `CancelFrame`) goes on at once, so the call ends without waiting for the grade.
- The transcript is graded in the background, bounded by `timeout` (default 120 s). The result comes through `on_result`, `on_grade_result`, `grader.result` and `await grader.wait()`. It is not sent down the pipeline, since the call has already ended.
- When the pipeline shuts down, the grader waits for a grade still in flight (up to `timeout`), so it is never dropped half-way. Your process waits; the caller doesn't.
- A grade that fails or times out still reports a result, with `error` set.

End the call with `await worker.queue_frame(EndFrame())` (for example in your transport's `on_client_disconnected` handler).

`AutessaCallGrade` has `passed` (True, False, or None when not graded), `turns` (what was graded), `grade` (the full result: `evaluation` and `expected_outcome_verdict`) and `error`.

## Options

| Option | Default | What it does |
|---|---|---|
| `agent_instructions` | required | What the bot is meant to do (its system prompt, or a summary). |
| `expected_outcome` | `None` | What a good call ends with. Without it, the grade is on how well the bot did overall. |
| `external_id` | `None` | Your id for the call, to find the grade later. |
| `evaluation_notes` | `None` | Extra guidance for the grader. |
| `timeout` | `120` | Seconds to wait for the grade after the call ends. |
| `on_result` | `None` | Called with the `AutessaCallGrade` (sync or async). |
| `evals` / `api_key` | from `AUTESSA_API_KEY` | An `AsyncEvals` client to use, or the key for a new one. |

`grader.turns` is the transcript so far; `grader.add_turn(role, text)` adds to it yourself.

## Grade a transcript you already have

```python
from pipecat_autessa_evals import grade_transcript

result = await grade_transcript(
    [("user", "Where is order 1042?"), ("bot", "It ships tomorrow.")],
    agent_instructions="You help customers track orders.",
    expected_outcome="The agent gives the order status.",
)
print(result.passed)
```

Turns can be `(role, text)` pairs or `{"role", "content"}` dicts. `user`/`caller` become `USER` and `assistant`/`bot`/`agent` become `ASSISTANT`.

To grade many calls in the background, or to attack-test your bot before you ship it, use [`autessa-evals`](https://github.com/Autessa-Inc/autessa-python/tree/main/packages/autessa-evals) directly.

## Example

[`examples/evals_example.py`](examples/evals_example.py) runs a local voice bot (Whisper, Claude, Kokoro) and prints the grade when you end the call.

## License

Apache License 2.0. See [LICENSE](LICENSE).
