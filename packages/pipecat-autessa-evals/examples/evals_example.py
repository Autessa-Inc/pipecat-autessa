# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Grade a voice-bot conversation with Autessa evals when it ends.

Speech to text (Whisper) and text to speech (Kokoro) run locally; the LLM is Claude.

    pip install "pipecat-ai[local,silero,whisper,kokoro,anthropic]" pipecat-autessa-evals
    export AUTESSA_API_KEY="<keyId>:<secret>"
    export ANTHROPIC_API_KEY="<your key>"
    python evals_example.py

Ask the bot for a dentist appointment, then press Enter to end the call.
Whether the call passed, and why, is printed.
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

from pipecat_autessa_evals import AutessaCallGrade, AutessaCallGrader

INSTRUCTIONS = "You book dental cleanings. Ask for a day and time, then confirm it. Keep replies short."


def show(result: AutessaCallGrade) -> None:
    if result.error:
        print("Not graded:", result.error)
        return
    print("Passed:", result.passed)
    verdict = result.grade.expected_outcome_verdict if result.grade else None
    if verdict is not None:
        print("Outcome:", verdict.rating)


async def main() -> None:
    transport = LocalAudioTransport(LocalAudioTransportParams(audio_in_enabled=True, audio_out_enabled=True))
    llm = AnthropicLLMService(api_key=os.environ["ANTHROPIC_API_KEY"], model="claude-opus-5-5")
    context = LLMContext([{"role": "system", "content": INSTRUCTIONS}])
    aggregators = LLMContextAggregatorPair(
        context, user_params=LLMUserAggregatorParams(vad_analyzer=SileroVADAnalyzer())
    )

    grader = AutessaCallGrader(
        agent_instructions=INSTRUCTIONS,
        expected_outcome="The caller has a confirmed cleaning appointment.",
        external_id="demo-call",
        on_result=show,
    )

    pipeline = Pipeline(
        [
            transport.input(),
            WhisperSTTService(),
            grader.user(),  # before the user aggregator, which consumes transcriptions
            aggregators.user(),
            llm,
            grader,  # after the LLM, to hear what the bot says
            KokoroTTSService(),
            transport.output(),
            aggregators.assistant(),
        ]
    )
    worker = PipelineWorker(pipeline)

    async def end_on_enter() -> None:
        await asyncio.to_thread(input, "Press Enter to end the call. ")
        await worker.queue_frame(EndFrame())  # ends the call; the grade is printed when it is ready

    ender = asyncio.create_task(end_on_enter())
    runner = WorkerRunner(handle_sigint=True)
    await runner.add_workers(worker)
    await runner.run()
    ender.cancel()


if __name__ == "__main__":
    asyncio.run(main())
