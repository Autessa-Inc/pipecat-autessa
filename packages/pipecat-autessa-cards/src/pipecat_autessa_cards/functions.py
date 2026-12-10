# Copyright 2026 Autessa, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Autessa Agent Cards as Pipecat function calls.

These wrap ``autessa.cards.card_tools``, so the LLM sees the same functions and the same answers as in every
other Autessa library. No answer ever holds a card number.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from loguru import logger
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema

from autessa.cards import CARD_TOOL_NAMES, AgentCardIntent, AsyncAutessaCards, CardTool, card_tools
from autessa.core import AutessaError

__all__ = ["AutessaCardFunctions", "CARD_FUNCTION_NAMES"]

#: Every function this package offers, in order (the same names as ``autessa.cards.CARD_TOOL_NAMES``).
CARD_FUNCTION_NAMES = CARD_TOOL_NAMES

#: What the bot hears when Autessa can't be used at all (a key, permission or server problem). The details
#: go to the log, not to the caller.
_UNAVAILABLE = "Payments aren't available right now. Tell the caller you can't pay at the moment."

Handler = Callable[[Any], Awaitable[None]]


class AutessaCardFunctions:
    """Autessa Agent Cards as Pipecat function calls.

    Register the handlers on your LLM service and give the LLM the tools::

        cards = AutessaCardFunctions()
        cards.register(llm)
        context = LLMContext(messages, tools=cards.tools_schema())

    A card number never reaches the LLM. When a request waits for a person's approval, the result tells the
    LLM to call ``check_payment_request``, which waits up to ``check_wait_seconds`` for the push approval.

    Args:
        api_key: Your Autessa key (``AUTESSA_API_KEY`` when left out). It needs "Pay with Agent Cards".
        cards: An ``AsyncAutessaCards`` client to use instead.
        card_id: The card used when the LLM doesn't name one. Without it, the key's only card is used.
        only / exclude: Pick functions by name (see ``CARD_FUNCTION_NAMES``).
        check_wait_seconds: How long ``check_payment_request`` waits for the approver before it answers
            "still waiting" (default 20, so the caller isn't left in silence for long).
        on_request: Called (sync or async) with each payment request (an ``AgentCardIntent``) a function gets
            back, for example to hand an approved request to your checkout code.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        cards: AsyncAutessaCards | None = None,
        card_id: str | None = None,
        only: Sequence[str] | None = None,
        exclude: Sequence[str] | None = None,
        check_wait_seconds: float = 20,
        on_request: Callable[[AgentCardIntent], Any] | None = None,
    ) -> None:
        self._cards = cards or AsyncAutessaCards(api_key)
        self._check_wait = max(0.0, float(check_wait_seconds))
        self._tools = card_tools(self._cards, card_id=card_id, check_wait_seconds=self._check_wait, only=only,
                                 exclude=exclude, on_request=on_request)
        self._schemas = [
            FunctionSchema(name=t.name, description=t.description, properties=t.input_schema["properties"],
                           required=list(t.input_schema["required"]))
            for t in self._tools
        ]
        self._handlers: dict[str, Handler] = {t.name: self._wrap(t) for t in self._tools}

    @property
    def cards(self) -> AsyncAutessaCards:
        """The Agent Cards client the functions use."""
        return self._cards

    @property
    def function_schemas(self) -> list[FunctionSchema]:
        """The functions' schemas."""
        return list(self._schemas)

    def tools_schema(self) -> ToolsSchema:
        """The functions as a ``ToolsSchema`` for ``LLMContext(..., tools=...)``."""
        return ToolsSchema(standard_tools=self.function_schemas)

    @property
    def handlers(self) -> dict[str, Handler]:
        """Function name to handler, if you register them yourself."""
        return dict(self._handlers)

    def register(self, llm: Any) -> None:
        """Register every handler on a Pipecat LLM service."""
        for name, handler in self._handlers.items():
            if name == "check_payment_request":
                try:
                    llm.register_function(name, handler, timeout_secs=self._check_wait + 30)
                    continue
                except TypeError:  # a Pipecat without per-function timeouts
                    pass
            llm.register_function(name, handler)

    @staticmethod
    def _wrap(tool: CardTool) -> Handler:
        async def handler(params: Any) -> None:
            try:
                text = await tool.arun(dict(params.arguments or {}))
            except AutessaError as err:
                logger.warning(f"Autessa Agent Cards call failed: {err.code} {err.message}")
                text = _UNAVAILABLE
            await params.result_callback(text)

        return handler
