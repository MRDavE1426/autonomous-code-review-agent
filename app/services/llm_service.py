"""Thin wrapper around LangChain's ChatOpenAI."""

from __future__ import annotations

import logging
from typing import List, Optional

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

from app.config.settings import get_settings

logger = logging.getLogger(__name__)


class LLMError(Exception):
    """Raised when the LLM provider fails (network, auth, quota, empty reply)."""


class LLMService:
    def __init__(self, model: Optional[ChatOpenAI] = None) -> None:
        settings = get_settings()
        self._model = model or ChatOpenAI(
            model=settings.openai_model,
            api_key=settings.openai_api_key,
            base_url=settings.llm_base_url or None,
            temperature=0,
            timeout=settings.llm_timeout_seconds,
            max_retries=2,
        )

    def complete(self, system_prompt: str, user_prompt: str) -> str:
        messages: List[BaseMessage] = [
            SystemMessage(content=system_prompt),
            HumanMessage(content=user_prompt),
        ]
        try:
            reply = self._model.invoke(messages)
        except Exception as exc:  # openai.* errors, timeouts, auth, rate limits
            logger.error("LLM call failed: %s", exc.__class__.__name__)
            raise LLMError(f"LLM request failed: {exc.__class__.__name__}") from exc
        content = reply.content if isinstance(reply.content, str) else str(reply.content)
        if not content.strip():
            raise LLMError("LLM returned an empty response")
        return content


_service: Optional[LLMService] = None


def get_llm_service() -> LLMService:
    global _service
    if _service is None:
        _service = LLMService()
    return _service


def reset_llm_service() -> None:
    global _service
    _service = None
