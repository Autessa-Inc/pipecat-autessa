# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A voice bot that orders office supplies with Autessa Agent Cards.

Speech to text (Whisper) and text to speech (Kokoro) run locally; the LLM is Claude.

    pip install "pipecat-ai[local,silero,whisper,kokoro,anthropic]" pipecat-autessa-cards
    export AUTESSA_API_KEY="<keyId>:<secret>"      # an API key with "Pay with Agent Cards"
    export ANTHROPIC_API_KEY="<your key>"
    python cards_example.py

Ask the bot for printer paper. If your rules ask for approval, approve the push notification on your
phone; the bot checks back and tells you. Each request's status is printed. Press Enter to end the call.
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

from autessa.cards import AgentCardIntent
from pipecat_autessa_cards import AutessaCardFunctions

INSTRUCTIONS = (
    "You order office supplies for the caller. Keep replies to one short sentence. "
    "To buy, call request_purchase with the store, the total in cents and why. "
    "If it is waiting for approval, say so, then call check_payment_request. "
    "Never read request ids aloud."
)


def show(request: AgentCardIntent) -> None:
    print(request.status, request.merchant_name, request.amount_cents)


async def main() -> None:
    transport = LocalAudioTransport(LocalAudioTransportParams(audio_in_enabled=True, audio_out_enabled=True))
    llm = AnthropicLLMService(api_key=os.environ["ANTHROPIC_API_KEY"], model="claude-opus-5-5")

    cards = AutessaCardFunctions(on_request=show)
    cards.register(llm)

    context = LLMContext([{"role": "system", "content": INSTRUCTIONS}], tools=cards.tools_schema())
    aggregators = LLMContextAggregatorPair(
        context, user_params=LLMUserAggregatorParams(vad_analyzer=SileroVADAnalyzer())
    )

    pipeline = Pipeline(
        [
            transport.input(),
            WhisperSTTService(),
            aggregators.user(),
            llm,
            KokoroTTSService(),
            transport.output(),
            aggregators.assistant(),
        ]
    )
    worker = PipelineWorker(pipeline)

    async def end_on_enter() -> None:
        await asyncio.to_thread(input, "Press Enter to end the call. ")
        await worker.queue_frame(EndFrame())

    ender = asyncio.create_task(end_on_enter())
    runner = WorkerRunner(handle_sigint=True)
    await runner.add_workers(worker)
    await runner.run()
    ender.cancel()


if __name__ == "__main__":
    asyncio.run(main())
