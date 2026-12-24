"""Purpose: Centralized LLM Gateway for NexaPilot AI using Groq."""

from functools import lru_cache

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from langchain_groq import ChatGroq

from app.config import get_settings
from app.logging_config import get_logger

logger = get_logger(__name__)


@lru_cache
def get_main_llm() -> ChatGroq:
    settings = get_settings()
    return ChatGroq(
        model=settings.groq_main_model,
        api_key=settings.groq_api_key or "dummy-groq-key-for-ci",
        temperature=0.2,
        max_retries=2,
    )


@lru_cache
def get_fast_llm() -> ChatGroq:
    settings = get_settings()
    return ChatGroq(
        model=settings.groq_fast_model,
        api_key=settings.groq_api_key or "dummy-groq-key-for-ci",
        temperature=0.0,
        max_retries=2,
    )


async def call_lite_llm(
    prompt: str, system_instruction: str | None = None, use_fast: bool = True
) -> str:
    """Sends a prompt through the configured Groq LLM."""
    settings = get_settings()
    selected_llm = get_fast_llm() if use_fast else get_main_llm()
    model_label = settings.groq_fast_model if use_fast else settings.groq_main_model

    try:
        messages: list[BaseMessage] = []
        if system_instruction:
            messages.append(SystemMessage(content=system_instruction))
        messages.append(HumanMessage(content=prompt))

        response = await selected_llm.ainvoke(messages)
        return str(response.content)

    except Exception as e:
        logger.exception(
            "llm_invocation_failed",
            provider="groq",
            model=model_label,
            error=str(e),
        )
        raise
