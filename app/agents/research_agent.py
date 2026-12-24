"""Research Agent — gathers internal RAG, DuckDuckGo, and fallback web search data."""

import asyncio

from app.agents.base import GraphState, log_step
from app.core.rag import hybrid_corporate_search

# TEMPORARILY DISABLED APOLLO TO PREVENT PAID API USAGE — SWITCHED TO DUCKDUCKGO
# from app.tools.apollo import enrich_company_via_apollo
from app.tools.duckduckgo_search import search_via_duckduckgo
from app.tools.web_search import web_search

name = "research_agent"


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

    # Run independent internal RAG and external DuckDuckGo lookups concurrently.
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

    # Apollo.io B2B enrichment temporarily disabled to avoid paid API calls.

    # Fallback Web Search (Tavily) if DuckDuckGo returns no results
    web_results = []
    if not duckduckgo_data and query:
        web_results = await web_search(str(query))

    research_notes = {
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
            f"{name}: completed hybrid research (RAG, DuckDuckGo, Web) for {query!r}",
        ),
    }
