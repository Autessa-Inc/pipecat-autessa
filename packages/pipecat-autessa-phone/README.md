# pipecat-autessa-phone

Run a [Pipecat](https://github.com/pipecat-ai/pipecat) bot on an Autessa phone number. Autessa
answers the call and streams the audio to your server; your Pipecat pipeline is the brain.

> Private preview. Not yet released. Uses Autessa's external-agent phone routing.

Needs Pipecat 1.15 or later; tested with v1.15.0 and v1.16.0. Maintained by Autessa.

## Quickstart

1. **Install:**

   Today, install from GitHub, Autessa packages first. The repos are private for now, so you need read access to them. Sign in first: `gh auth login`, then `gh auth setup-git`.

   ```bash
   pip install "autessa-core @ git+https://github.com/Autessa-Inc/autessa-python@fb6330ddea51fd46ed372a4de748519784acd7a2#subdirectory=packages/autessa-core"
   pip install "autessa-phone @ git+https://github.com/Autessa-Inc/autessa-python@fb6330ddea51fd46ed372a4de748519784acd7a2#subdirectory=packages/autessa-phone"
   pip install "pipecat-autessa-phone @ git+https://github.com/Autessa-Inc/pipecat-autessa#subdirectory=packages/pipecat-autessa-phone"
   ```

   After release: `pip install pipecat-autessa-phone`

2. **Set your key** (to route a number to your server), then route it:

   ```bash
   export AUTESSA_API_KEY="<keyId>:<secret>"
   python -c "from autessa.phone import Phone; print(Phone().connect_external_agent('<number id>', 'wss://agent.example.com/call', auth_secret_name='agent-ws-secret').phone_number)"
   ```

   On Windows (PowerShell):

   ```powershell
   $env:AUTESSA_API_KEY = "<keyId>:<secret>"
   python -c "from autessa.phone import Phone; print(Phone().connect_external_agent('<number id>', 'wss://agent.example.com/call', auth_secret_name='agent-ws-secret').phone_number)"
   ```

   Output:

   ```
   +14155550142
   ```

3. **Answer calls with Pipecat:**

   ```python
   import os

   from fastapi import FastAPI, WebSocket
   from pipecat_autessa_phone import AutessaPhoneTransport, read_start

   app = FastAPI()

   @app.websocket("/call")
   async def call(websocket: WebSocket):
       await websocket.accept()
       started = await read_start(websocket, auth_secret=os.environ["AGENT_WS_SECRET"])
       transport = AutessaPhoneTransport(websocket, started)
       print("Call from", started.from_number)
       ...  # build and run your pipeline with transport.input() and transport.output()
   ```

   Output, when someone calls the number:

   ```
   Call from +15555550123
   ```

## Reference

- `read_start(websocket, auth_secret=None)` reads Autessa's `start` message and returns an `AutessaCall`
  (`call_id`, `number_id`, `from_number`, `to_number`, `sample_rate`). With `auth_secret`, a call whose
  `auth` value doesn't match raises `AutessaCallError`, so only Autessa can reach your bot.
- `AutessaPhoneTransport(websocket, call, hang_up_on_end=True, **params)` returns a
  `FastAPIWebsocketTransport` with audio in and out and the Autessa serializer.
- `AutessaFrameSerializer` turns caller audio (mu-law 8 kHz) into `InputAudioRawFrame`, keypad
  presses into `InputDTMFFrame`, bot audio into `media`, and interruptions into `clear`.
  `EndFrame` sends `hangup`.
- Push `transfer_frame("+15555550199")`, `mark_frame("name")` or `hangup_frame()` to control the call.
- **Refused transfers:** a transfer to a number that is not on the transfer allow-list is refused, and
  the call goes on. Autessa sends `{"event": "error", "code": "TRANSFER_NOT_ALLOWED", "message": ...}`;
  the serializer turns it into an `AutessaPhoneErrorFrame`. That frame is an `LLMMessagesAppendFrame`,
  so the context aggregator adds a note to the LLM context and runs the LLM, and your agent tells the
  caller. Pass `on_error=` to `AutessaPhoneTransport` (or the serializer) to get the typed `ErrorEvent`
  too. `InputParams(error_role="system", run_llm_on_transfer_refused=True)` change how the note is added.
- Run your bot with `PipelineParams(audio_in_sample_rate=8000, audio_out_sample_rate=8000)`.
- Use the number's `AUDIO` mode. (`TEXT` mode, where Autessa does the speech, doesn't need Pipecat.)
- Set `firewall=True` and `redact_after_call=True` on the number's routing to have Autessa check the
  caller's voice and redact the recording after the call.

## Run the example

[`examples/phone_example.py`](examples/phone_example.py) is a full server. Speech runs locally (Whisper, Kokoro); the LLM is Claude.

```bash
pip install "pipecat-ai[websocket,silero,whisper,kokoro,anthropic]" pipecat-autessa-phone uvicorn
export ANTHROPIC_API_KEY="<your key>" AGENT_WS_SECRET="<secret value>"
uvicorn phone_example:app --app-dir examples --port 8765
```

On Windows (PowerShell):

```powershell
pip install "pipecat-ai[websocket,silero,whisper,kokoro,anthropic]" pipecat-autessa-phone uvicorn
$env:ANTHROPIC_API_KEY = "<your key>"
$env:AGENT_WS_SECRET = "<secret value>"
uvicorn phone_example:app --app-dir examples --port 8765
```

Put it behind `wss://` and route a number to it (step 2).

## License

Apache License 2.0.
