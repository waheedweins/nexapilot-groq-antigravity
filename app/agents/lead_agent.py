"""Lead Agent — scores and qualifies a lead using research notes.

Uses the centralized Groq LLM client when configured, falling back to
deterministic heuristics for tests and CI/CD.
"""

import re
from enum import StrEnum

from app.agents.base import GraphState, log_step
from app.config import get_settings
from app.core.llm import call_lite_llm
from app.logging_config import get_logger

name = "lead_agent"
logger = get_logger(__name__)


class LeadScore(StrEnum):
    HOT = "hot"
    WARM = "warm"
    COLD = "cold"


_LABELED_SCORE_RE = re.compile(
    r"(?im)(?:lead\s*score|score|classification|rating|tier)"
    r"\s*[:\-–—*`#]+\s*\*{0,2}\b(hot|warm|cold)\b\*{0,2}"
)
_LINE_SCORE_RE = re.compile(
    r"(?im)^\s*(?:[#>*\-+]|\d+\.)?\s*\*{0,2}\b(hot|warm|cold)\b\*{0,2}\s*(?:[:\-–—|]|$)"
)
_NEGATED_SCORE_RE = re.compile(
    r"(?i)\b(?:not|neither|nor|less\s+than|non)[- ]+(?:a\s+)?(?:very\s+)?(hot|warm|cold)\b"
)
_BARE_SCORE_RE = re.compile(r"(?i)\b(hot|warm|cold)\b")


def parse_lead_score(response_text: str | None) -> LeadScore | None:
    """Extract a lead score ('hot', 'warm', or 'cold') from LLM response text."""
    if not response_text or not response_text.strip():
        return None

    labeled_match = _LABELED_SCORE_RE.search(response_text)
    if labeled_match:
        return LeadScore(labeled_match.group(1).lower())

    line_match = _LINE_SCORE_RE.search(response_text)
    if line_match:
        return LeadScore(line_match.group(1).lower())

    sanitized = _NEGATED_SCORE_RE.sub(" ", response_text)
    bare_matches = [m.group(1).lower() for m in _BARE_SCORE_RE.finditer(sanitized)]
    if len(bare_matches) == 1:
        return LeadScore(bare_matches[0])

    if bare_matches:
        head_match = _BARE_SCORE_RE.search(sanitized[:300])
        if head_match:
            return LeadScore(head_match.group(1).lower())

    return None


def _has_usable_research_notes(research_notes: list[dict]) -> bool:
    """Checks whether research notes contain actionable data from any source schema."""
    for entry in research_notes:
        if not isinstance(entry, dict):
            continue
        # Legacy flat snippet format: {"url": "...", ...}
        if entry.get("url"):
            return True
        # Current hybrid research_agent format
        if entry.get("internal_rag_context"):
            return True
        for key in ("external_duckduckgo_snippets", "external_web_snippets"):
            snippets = entry.get(key)
            if isinstance(snippets, list) and any(
                isinstance(s, dict) and s.get("url") for s in snippets
            ):
                return True
        apollo_data = entry.get("external_apollo_firmographics")
        if isinstance(apollo_data, dict) and apollo_data:
            return True
    return False


async def _score_with_llm(payload: dict, research_notes: list[dict]) -> tuple[str, str]:
    settings = get_settings()

    if settings.llm_provider.lower() == "groq" and not settings.is_test:
        try:
            prompt = f"""
            Analyze the following business lead and research notes.
            Classify the lead score strictly as 'hot', 'warm', or 'cold'.
            Provide a concise reasoning for your decision.

            Payload: {payload}
            Research Notes: {research_notes}
            """
            system_prompt = "You are an expert AI Lead Qualification Agent."

            response_content = await call_lite_llm(
                prompt, system_instruction=system_prompt, use_fast=True
            )
            parsed = parse_lead_score(response_content)
            score = parsed.value if parsed is not None else LeadScore.WARM.value
            return score, response_content

        except Exception as e:
            logger.exception("lead_llm_scoring_failed_falling_back", error=str(e))

    # Deterministic fallback heuristic (used in tests / when LLM fails)
    has_website = bool(payload.get("website"))
    has_notes = _has_usable_research_notes(research_notes)

    if has_website and has_notes:
        return (
            LeadScore.WARM.value,
            "Company has an active web presence and research notes were found.",
        )
    if has_website:
        return LeadScore.WARM.value, "Company has a website; research was inconclusive."
    return LeadScore.COLD.value, "No website or usable research notes were found."


async def run(state: GraphState) -> GraphState:
    payload = state.get("payload", {})
    research_notes = state.get("research_notes", [])

    score, reasoning = await _score_with_llm(payload, research_notes)

    return {
        "lead_score": score,
        "lead_reasoning": reasoning,
        "log": log_step(state, f"{name}: scored lead as '{score}'"),
    }
