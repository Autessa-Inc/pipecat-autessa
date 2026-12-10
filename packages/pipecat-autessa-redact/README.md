# pipecat-autessa-redact

Autessa SecurePass for [Pipecat](https://github.com/pipecat-ai/pipecat). It records the caller and
the bot on separate channels, and when the call ends it redacts card numbers and other sensitive
data from the **full** recording.

> Private preview. Not yet released. Uses SecurePass chunked uploads.

Needs Pipecat 1.15 or later; tested with v1.15.0 and v1.16.0. Maintained by Autessa.

## Quickstart

1. **Install:**

   Today, install from GitHub, Autessa packages first. The repos are private for now, so you need read access to them. Sign in first: `gh auth login`, then `gh auth setup-git`.

   ```bash
   pip install "autessa-core @ git+https://github.com/Autessa-Inc/autessa-python@fb6330ddea51fd46ed372a4de748519784acd7a2#subdirectory=packages/autessa-core"
   pip install "autessa-redact @ git+https://github.com/Autessa-Inc/autessa-python@fb6330ddea51fd46ed372a4de748519784acd7a2#subdirectory=packages/autessa-redact"
   pip install "pipecat-autessa-redact @ git+https://github.com/Autessa-Inc/pipecat-autessa#subdirectory=packages/pipecat-autessa-redact"
   ```

   After release: `pip install pipecat-autessa-redact`

2. **Set your key:**

   An Autessa key has two parts, an id and a secret joined by a colon (`id:secret`); paste the whole thing.

   ```bash
   export AUTESSA_API_KEY="<your Autessa key>"
   ```

   On Windows (PowerShell):

   ```powershell
   $env:AUTESSA_API_KEY = "<your Autessa key>"
   ```

3. **Add it after the output transport:**

   ```python
   from pipecat_autessa_redact import AutessaRedactionProcessor

   def show(result):
       print(result.status, result.redacted_audio_url)
       for span in result.spans:
           print(" ", span["type"], span["startMs"], span["endMs"])

   recorder = AutessaRedactionProcessor(external_id="call-42", types=["CARD_NUMBER", "CARD_CVV"],
                                        wait=True, on_result=show)
   pipeline = Pipeline([transport.input(), stt, aggregators.user(), llm, tts,
                        transport.output(), recorder, aggregators.assistant()])
   ```

   Output, after a call where the caller read out a card number:

   ```
   COMPLETED https://files.example.com/redacted/call-42.wav
     CARD_NUMBER 12040 19480
     CARD_CVV 23110 24350
   ```

   `wait=True` holds the end of the call until redaction finishes. Without it (the default), the
   result arrives as soon as the recording is finalized, with status `QUEUED`; get the redacted call
   later with `wait_for_item(result.item_id)` or a `webhook_url`.

## End the call with an EndFrame

The recording is finalized, and redacted, only when an `EndFrame` (or `CancelFrame`) reaches the
processor. When the call is over, queue one on your `PipelineWorker`:

```python
from pipecat.frames.frames import EndFrame

worker = PipelineWorker(pipeline)

@transport.event_handler("on_client_disconnected")
async def on_client_disconnected(transport, client):
    await worker.queue_frame(EndFrame())
```

Cancelling the worker sends a `CancelFrame`: the recording is still finalized, but the processor does not
wait for the redacted result. Stopping the process without either frame leaves the recording
unfinalized, and nothing is redacted.

## How it works

- **Nothing changes during the call.** Every frame passes through right away. Redaction never runs live.
- **The end of the call is held only briefly.** The `EndFrame` waits while the last audio is uploaded
  and the recording is finalized. With `wait=True` it also waits for redaction to finish, up to
  `timeout` (900 s), so your pipeline doesn't finish until then.
- **Two channels:** the caller (`InputAudioRawFrame`) is channel 0 and the bot (`OutputAudioRawFrame`)
  is channel 1, both stored as 16-bit PCM at `sample_rate`. Gaps are filled with silence, so both
  channels keep the same timeline.
- **Chunks:** audio is uploaded every `chunk_seconds` (10 by default), so a long call is never held in memory.
- **At the end:** on `EndFrame` (or `CancelFrame`) the recording is finalized with the number of chunks
  sent on each channel (`{"0": n, "1": m}`), so a short upload is rejected instead of half-redacted, and
  SecurePass redacts the whole thing.
- **Missing chunks are sent again once.** Every chunk sent is also kept in a temporary spool file on disk
  (not in memory). If Autessa reports chunks missing at finalize, they are sent again from the spool and
  the call is finalized once more; the file is deleted after finalize. If any are still missing, the
  result has `status="FAILED"` and an `error` naming each channel and seq. Then an `AutessaRedactionResult` frame goes downstream, `on_result` is called, and
  the `on_redaction_result` event fires. With `webhook_url`, Autessa also POSTs the result there.
- **Failures never break the call.** Upload errors go upstream as an `ErrorFrame`; the result then has
  `status="FAILED"` and `error`.

## Options

| Option | Default | Meaning |
|---|---|---|
| `external_id` | none | Your id for the call. |
| `types` | company settings | What to redact, for example `["CARD_NUMBER", "SSN"]`. |
| `language` | auto | `en`, `es` or `auto`. |
| `sample_rate` | 16000 | The rate the recording is stored at. |
| `chunk_seconds` | 10 | How often audio is uploaded. |
| `wait` | False | Hold the `EndFrame` until redaction finishes, so the result has the redacted audio. By default (and always on `CancelFrame`) the result has status `QUEUED`: read it later with `wait_for_item`. |
| `timeout` | 900 | Seconds to wait for redaction when `wait=True`. |
| `fetch_transcript` | False | Put the redacted transcript in `result.transcript`. |
| `webhook_url` | none | Where Autessa POSTs the finished item. |
| `on_result` | none | Your callback (sync or async). |

`AutessaRedactionResult` has `item_id`, `status`, `redacted_audio_url`, `transcript_url`, `spans`,
`transcript`, `error` and the full `item`.

## Run the example

[`examples/redact_example.py`](examples/redact_example.py) is a voice bot on your computer that takes a card payment.
Say a test card number (for example 4111 1111 1111 1111), then press Ctrl+C.

```bash
pip install "pipecat-ai[local,silero,whisper,kokoro,anthropic]" pipecat-autessa-redact
export AUTESSA_API_KEY="<your Autessa key>"
export ANTHROPIC_API_KEY="<your Anthropic key>"
python examples/redact_example.py
```

On Windows (PowerShell):

```powershell
pip install "pipecat-ai[local,silero,whisper,kokoro,anthropic]" pipecat-autessa-redact
$env:AUTESSA_API_KEY = "<your Autessa key>"
$env:ANTHROPIC_API_KEY = "<your Anthropic key>"
python examples\redact_example.py
```

## License

Apache License 2.0.
