# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Record a voice-bot conversation and redact it with Autessa SecurePass when it ends.

Speech to text (Whisper) and text to speech (Kokoro) run locally; the LLM is Claude.

    pip install "pipecat-ai[local,silero,whisper,kokoro,anthropic]" pipecat-autessa-redact
    export AUTESSA_API_KEY="<keyId>:<secret>"
    export ANTHROPIC_API_KEY="<your key>"
    python redact_example.py

Say a test card number, for example "my card is 4111 1111 1111 1111", then press Enter to end
the call. Ending with an EndFrame is what finalizes the recording.
The redacted recording's link and what was redacted are printed.
"""

import asyncio
import os

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import EndFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.services.anthropic.llm import AnthropicLLMService
from pipecat.services.kokoro.tts import KokoroTTSService
from pipecat.services.whisper.stt import WhisperSTTService
from pipecat.transports.local.audio import LocalAudioTransport, LocalAudioTransportParams
from pipecat.workers.runner import WorkerRunner

from pipecat_autessa_redact import AutessaRedactionProcessor, AutessaRedactionResult


def show(result: AutessaRedactionResult) -> None:
    print("Redaction:", result.status)
    print("Redacted audio:", result.redacted_audio_url)
    for span in result.spans:
        print(f"  {span['type']} from {span['startMs']} ms to {span['endMs']} ms")


async def main() -> None:
    transport = LocalAudioTransport(LocalAudioTransportParams(audio_in_enabled=True, audio_out_enabled=True))
    llm = AnthropicLLMService(api_key=os.environ["ANTHROPIC_API_KEY"], model="claude-opus-5-5")
    context = LLMContext([{"role": "system", "content": "You take card payments for a store. Keep replies short."}])
    aggregators = LLMContextAggregatorPair(
        context, user_params=LLMUserAggregatorParams(vad_analyzer=SileroVADAnalyzer())
    )

    recorder = AutessaRedactionProcessor(
        external_id="demo-call",
        types=["CARD_NUMBER", "CARD_EXPIRY", "CARD_CVV"],
        on_result=show,
        wait=True,  # for this demo, wait for the redacted audio before the pipeline finishes
    )

    pipeline = Pipeline(
        [
            transport.input(),
            WhisperSTTService(),
            aggregators.user(),
            llm,
            KokoroTTSService(),
            transport.output(),
            recorder,  # after the output, so it hears both sides
            aggregators.assistant(),
        ]
    )
    worker = PipelineWorker(pipeline)

    async def end_on_enter() -> None:
        await asyncio.to_thread(input, "Press Enter to end the call. ")
        await worker.queue_frame(EndFrame())  # finalizes the recording, then redacts it

    ender = asyncio.create_task(end_on_enter())
    runner = WorkerRunner(handle_sigint=True)
    await runner.add_workers(worker)
    await runner.run()
    ender.cancel()


if __name__ == "__main__":
    asyncio.run(main())
