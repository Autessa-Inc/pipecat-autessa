# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Answer an Autessa phone number with a Pipecat bot.

Autessa handles the phone line and connects to this server's websocket for each call
(EXTERNAL_AGENT routing, AUDIO mode). Speech runs locally (Whisper, Kokoro); the LLM is Claude.

    pip install "pipecat-ai[websocket,silero,whisper,kokoro,anthropic]" pipecat-autessa-phone uvicorn
    export ANTHROPIC_API_KEY="<your key>"
    export AGENT_WS_SECRET="<the value of the Autessa Secret named in authSecretName>"
    uvicorn phone_example:app --port 8765

Expose the port as wss:// (for example behind your load balancer), then point a number at it:

    from autessa.phone import Phone
    Phone().connect_external_agent("<number id>", "wss://agent.example.com/call",
                                   auth_secret_name="agent-ws-secret")
"""

import os

from fastapi import FastAPI, WebSocket
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.services.anthropic.llm import AnthropicLLMService
from pipecat.services.kokoro.tts import KokoroTTSService
from pipecat.services.whisper.stt import WhisperSTTService
from pipecat.workers.runner import WorkerRunner

from pipecat_autessa_phone import AutessaCallError, AutessaPhoneTransport, read_start

app = FastAPI()


@app.websocket("/call")
async def call(websocket: WebSocket) -> None:
    await websocket.accept()
    try:
        started = await read_start(websocket, auth_secret=os.environ["AGENT_WS_SECRET"])
    except AutessaCallError:
        await websocket.close(code=1008)
        return

    transport = AutessaPhoneTransport(websocket, started)
    context = LLMContext(
        [{"role": "system", "content": f"You answer the phone for a store. The caller is {started.from_number}. Be brief."}]
    )
    aggregators = LLMContextAggregatorPair(
        context, user_params=LLMUserAggregatorParams(vad_analyzer=SileroVADAnalyzer())
    )
    pipeline = Pipeline(
        [
            transport.input(),
            WhisperSTTService(),
            aggregators.user(),
            AnthropicLLMService(api_key=os.environ["ANTHROPIC_API_KEY"], model="claude-opus-5-5"),
            KokoroTTSService(),
            transport.output(),
            aggregators.assistant(),
        ]
    )
    worker = PipelineWorker(pipeline, params=PipelineParams(audio_in_sample_rate=8000, audio_out_sample_rate=8000))

    @transport.event_handler("on_client_disconnected")
    async def on_disconnected(transport, client):
        await worker.cancel()

    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)
    await runner.run()
