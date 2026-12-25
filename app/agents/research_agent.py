"""Research Agent — gathers internal RAG, DuckDuckGo, and fallback web search data."""

import asyncio
from urllib.parse import urlparse

from app.agents.base import GraphState, log_step
from app.core.rag import hybrid_corporate_search
from app.tools.duckduckgo_search import search_via_duckduckgo
from app.tools.web_search import web_search

name = "research_agent"


def _has_quality_results(results: list[dict]) -> bool:
    """Evaluates search result quality (URL + non-empty content), not just list length."""
    return any(
        isinstance(item, dict)
        and bool(item.get("url"))
        and bool(str(item.get("content") or "").strip())
        for item in results
    )


def _extract_domain(website: str | None) -> str | None:
    if not website:
        return None
    candidate = website.strip()
    if "://" not in candidate:
        candidate = f"https://{candidate}"
    host = urlparse(candidate).hostname
    return host.lower().removeprefix("www.") if host else None


async def run(state: GraphState) -> GraphState:
    payload = state.get("payload", {})
    company_name = payload.get("company_name", "")
    website = payload.get("website", "")
    query = (
        payload.get("query")
        or website
        or company_name
        or payload.get("topic", "")
    )

    async def _empty_list() -> list[dict]:
        return []

    rag_coro = hybrid_corporate_search(query=str(query)) if query else _empty_list()

    if query or website:
        search_query = (
            f"{company_name} {website} company overview"
            if company_name
            else str(query)
        )
        ddg_coro = search_via_duckduckgo(search_query)
    else:
        ddg_coro = _empty_list()

    internal_knowledge, duckduckgo_data = await asyncio.gather(rag_coro, ddg_coro)

    # Trigger Tavily fallback when DuckDuckGo returned no quality results.
    web_results: list[dict] = []
    if not _has_quality_results(duckduckgo_data) and query:
        web_results = await web_search(str(query))

    sources: list[dict] = []
    for doc in internal_knowledge:
        sources.append(
            {
                "url": None,
                "source_type": "internal_rag",
                "title": doc.get("source"),
                "snippet": doc.get("content"),
            }
        )
    for snippet in duckduckgo_data:
        if snippet.get("url") and str(snippet.get("content") or "").strip():
            sources.append(
                {
                    "url": snippet.get("url"),
                    "source_type": "duckduckgo",
                    "title": snippet.get("title"),
                    "snippet": snippet.get("content"),
                }
            )
    for snippet in web_results:
        if snippet.get("url"):
            sources.append(
                {
                    "url": snippet.get("url"),
                    "source_type": "tavily",
                    "title": snippet.get("title"),
                    "snippet": snippet.get("content"),
                }
            )

    research_notes = {
        "company_name": company_name or None,
        "domain": _extract_domain(website),
        "website": website or None,
        "industry": payload.get("industry"),
        "location": payload.get("location"),
        "employee_count": payload.get("employee_count"),
        "sources": sources,
        "internal_rag_context": internal_knowledge,
        "external_duckduckgo_snippets": duckduckgo_data,
        "external_web_snippets": web_results,
    }

    existing_notes = state.get("research_notes", [])
    updated_notes = (
        existing_notes + [research_notes]
        if isinstance(existing_notes, list)
        else [research_notes]
    )

    return {
        "research_notes": updated_notes,
        "log": log_step(
            state,
            f"{name}: completed structured research ({len(sources)} sources) for {query!r}",
        ),
    }
