"""Lead Intent & Execution Router (NexaPilot AI via Groq)."""

from pydantic import BaseModel, Field

from app.config import get_settings
from app.core.llm import get_fast_llm
from app.logging_config import get_logger

logger = get_logger(__name__)


class IntentClassification(BaseModel):
    mode: str = Field(description="Must be either 'live_research' or 'cached_operations'")
    reason: str = Field(description="Brief reason for the decision")


async def classify_lead_intent(task_type: str, payload: dict) -> str:
    """Classifies whether a lead task requires live web research or cached operations using Groq."""
    settings = get_settings()
    if settings.is_test:
        return "cached_operations"

    company = payload.get("company_name") or payload.get("domain") or str(payload)

    try:
        fast_llm = get_fast_llm()
        structured_llm = fast_llm.with_structured_output(IntentClassification)

        prompt = f"""
        Task Type: {task_type}
        Lead Input: {company}

        Choose 'live_research' if this requires fetching fresh external company data,
        scraping a live website, or real-time firmographic enrichment.
        Choose 'cached_operations' if it is a standard lead scoring rule,
        pipeline check, or operational review.
        """

        result: IntentClassification = await structured_llm.ainvoke(prompt)
        mode = (
            result.mode
            if result.mode in ("live_research", "cached_operations")
            else "cached_operations"
        )

        logger.info("lead_intent_classified_via_groq", mode=mode, target=company[:40])
        return mode

    except Exception as e:
        logger.error("lead_intent_classification_failed", error=str(e))
        return "cached_operations"
