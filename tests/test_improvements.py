"""Tests covering security hardening, caching, guardrails, and reliability improvements."""

import asyncio
import time
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError
from sqlalchemy import select

from app.agents import lead_agent, research_agent
from app.api import deps
from app.api.routers import agents as agents_router
from app.config import Settings
from app.core import cache, guardrails, output_guardrails
from app.database import session as db_session
from app.database.models import PromptCache
from app.tools import web_search

# --- Output Guardrails ---


def test_output_guardrails_redacts_secrets_and_driver_uris():
    text = (
        "Email alice@example.com "
        "Groq gsk_1234567890abcdefghijklmno "
        "Tavily tvly-1234567890abcdefghijklmno "
        "AWS AKIAIOSFODNN7EXAMPLE "
        "DB postgresql+asyncpg://user:pass@host:5432/db "
        "Redis redis://secret@localhost:6379/0 "
        "IP 192.168.1.10 "
        "Phone +923001234567"
    )
    sanitized = output_guardrails.sanitize_agent_output(text)
    assert "alice@example.com" not in sanitized
    assert "gsk_1234567890" not in sanitized
    assert "tvly-1234567890" not in sanitized
    assert "AKIAIOSFODNN7EXAMPLE" not in sanitized
    assert "postgresql+asyncpg://" not in sanitized
    assert "redis://secret@" not in sanitized
    assert "192.168.1.10" not in sanitized
    assert "+923001234567" not in sanitized


def test_output_guardrails_avoids_false_positives_and_uses_luhn():
    safe_text = "Timestamp 1700000000000, order 123456789012, version 999.999.999.999"
    assert output_guardrails.sanitize_agent_output(safe_text) == safe_text

    # Valid Luhn test card (4242...4242) must be redacted
    assert "<CREDIT_CARD_[REDACTED]>" in output_guardrails.sanitize_agent_output(
        "Card: 4242 4242 4242 4242"
    )
    # Invalid Luhn 16-digit number must be preserved
    assert output_guardrails.sanitize_agent_output("Ref: 4242424242424243") == (
        "Ref: 4242424242424243"
    )


def test_walk_and_sanitize_handles_nested_collections():
    payload = {"items": ["contact bob@acme.io", ("safe", "10.0.0.1")]}
    sanitized = output_guardrails.walk_and_sanitize(payload)
    assert sanitized["items"][0] == "contact <EMAIL_[REDACTED]>"
    assert sanitized["items"][1] == ("safe", "<IP_ADDRESS_[REDACTED]>")


# --- Input Guardrails ---


async def test_input_guardrail_rejects_excessive_depth():
    nested: dict = {"leaf": "ok"}
    for _ in range(guardrails.MAX_NESTING_DEPTH + 2):
        nested = {"child": nested}
    with pytest.raises(HTTPException) as exc:
        await guardrails.validate_input_guardrail(nested)
    assert exc.value.status_code == 400


async def test_input_guardrail_rejects_total_length_overflow():
    payload = {f"f{i}": "a" * 4500 for i in range(6)}
    with pytest.raises(HTTPException) as exc:
        await guardrails.validate_input_guardrail(payload)
    assert exc.value.status_code == 400


# --- Config ---


def test_config_is_test_setter_preserves_production():
    s = Settings(
        environment="production",
        api_key="real-key",
        n8n_webhook_secret="real-secret",
        database_url="postgresql+asyncpg://u:p@prod.db:5432/nexapilot",
        groq_api_key="gsk-real-key",
    )
    s.is_test = False
    assert s.environment == "production"


def test_config_production_requires_groq_key():
    with pytest.raises(ValidationError, match="GROQ_API_KEY"):
        Settings(
            environment="production",
            api_key="real-key",
            n8n_webhook_secret="real-secret",
            database_url="postgresql+asyncpg://u:p@prod.db:5432/nexapilot",
            llm_provider="groq",
            groq_api_key="",
        )


# --- Cache ---


def test_prompt_hash_normalizes_nested_structures():
    h1 = cache.generate_prompt_hash(
        "Lead_Qualification ",
        {"meta": {"B": " Two ", "a": "One"}, "tags": [" SaaS "]},
    )
    h2 = cache.generate_prompt_hash(
        "lead_qualification",
        {"meta": {"a": "one", "b": "two"}, "tags": ["saas"]},
    )
    assert h1 == h2


async def test_cache_upsert_and_corrupt_entry_handling():
    async with db_session.AsyncSessionLocal() as db:
        payload = {"company_name": "Acme"}
        await cache.set_cached_response(db, "lead_qualification", payload, {"v": 1})
        await cache.set_cached_response(db, "lead_qualification", payload, {"v": 2})

        cached = await cache.get_cached_response(db, "lead_qualification", payload)
        assert cached == {"v": 2}

        prompt_hash = cache.generate_prompt_hash("lead_qualification", payload)
        row = (
            await db.execute(select(PromptCache).where(PromptCache.prompt_hash == prompt_hash))
        ).scalar_one()
        row.response_data = "{not-valid-json"
        await db.commit()

        assert await cache.get_cached_response(db, "lead_qualification", payload) is None


async def test_invoke_returns_cache_hit_when_cached(client, monkeypatch):
    payload = {"company_name": "Cached Corp", "website": "https://cached.example"}
    cached_state = {
        "lead_score": "hot",
        "lead_reasoning": "Previously qualified.",
        "ops_result": {"action": "log_lead", "status": "executed"},
    }
    async with db_session.AsyncSessionLocal() as db:
        await cache.set_cached_response(db, "lead_qualification", payload, cached_state)

    async def fake_intent(task_type: str, p: dict) -> str:
        return "cached_operations"

    monkeypatch.setattr(agents_router, "classify_lead_intent", fake_intent)

    res = await client.post(
        "/v1/agents/invoke",
        headers={"X-API-Key": "test-api-key"},
        json={"task_type": "lead_qualification", "payload": payload},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "cache_hit"
    assert body["job_id"] == "cached"

    session_res = await client.get(
        f"/v1/agents/sessions/{body['session_id']}",
        headers={"X-API-Key": "test-api-key"},
    )
    assert session_res.status_code == 200
    assert session_res.json()["status"] == "completed"
    assert session_res.json()["state"]["lead_score"] == "hot"


async def test_invoke_rejects_invalid_task_type(client):
    res = await client.post(
        "/v1/agents/invoke",
        headers={"X-API-Key": "test-api-key"},
        json={"task_type": "unknown_task", "payload": {}},
    )
    assert res.status_code == 422


# --- Lead Agent Heuristic & Fallback ---


async def test_lead_agent_recognizes_hybrid_research_notes():
    hybrid_notes = [
        {
            "internal_rag_context": [],
            "external_duckduckgo_snippets": [
                {"title": "Acme", "url": "https://acme.example", "content": "SaaS company"}
            ],
            "external_web_snippets": [],
        }
    ]
    score, reasoning = await lead_agent._score_with_llm(
        {"website": "https://acme.example"}, hybrid_notes
    )
    assert score == "warm"
    assert "research notes were found" in reasoning


async def test_lead_agent_ignores_stub_web_results():
    stub_notes = [
        {
            "internal_rag_context": [],
            "external_duckduckgo_snippets": [],
            "external_web_snippets": [{"title": "Stub", "url": None, "content": "Stubbed"}],
        }
    ]
    assert not lead_agent._has_usable_research_notes(stub_notes)


async def test_lead_agent_falls_back_when_llm_raises(monkeypatch):
    monkeypatch.setattr(lead_agent.get_settings(), "is_test", False)

    async def boom(*args, **kwargs):
        raise RuntimeError("Groq outage")

    monkeypatch.setattr(lead_agent, "call_lite_llm", boom)

    score, reasoning = await lead_agent._score_with_llm(
        {"company_name": "Acme", "website": "https://acme.example"}, []
    )
    assert score == "warm"
    assert "inconclusive" in reasoning


# --- Auth & JWKS Cache ---


async def test_verify_auth0_returns_503_when_unconfigured(monkeypatch):
    settings = deps.get_settings()
    monkeypatch.setattr(settings, "auth0_domain", "")
    monkeypatch.setattr(settings, "auth0_audience", "")
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials="fake.jwt.token")
    with pytest.raises(HTTPException) as exc:
        await deps.verify_auth0_token(creds)
    assert exc.value.status_code == 503


async def test_fetch_jwks_caches_and_refreshes(monkeypatch):
    deps.clear_jwks_cache()
    calls = 0

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"keys": [{"kid": f"k{calls}", "kty": "RSA"}]}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url):
            nonlocal calls
            calls += 1
            return FakeResponse()

    monkeypatch.setattr(deps.httpx, "AsyncClient", FakeAsyncClient)

    first = await deps._fetch_jwks("example.auth0.com")
    second = await deps._fetch_jwks("example.auth0.com")
    refreshed = await deps._fetch_jwks("example.auth0.com", force_refresh=True)

    assert calls == 2
    assert first == second
    assert refreshed["keys"][0]["kid"] == "k2"
    deps.clear_jwks_cache()


# --- Health & Webhooks ---


async def test_readiness_returns_200_and_503(client, monkeypatch):
    res = await client.get("/health/ready")
    assert res.status_code == 200
    assert res.json()["database"] is True

    class BrokenSession:
        async def __aenter__(self):
            raise RuntimeError("DB down")

        async def __aexit__(self, *args):
            return None

    from app.api.routers import health as health_router

    monkeypatch.setattr(health_router, "AsyncSessionLocal", lambda: BrokenSession())
    res_down = await client.get("/health/ready")
    assert res_down.status_code == 503
    assert res_down.json()["status"] == "degraded"
    assert res_down.json()["database"] is False


async def test_webhook_secret_verification(client):
    import json

    from app.api.routers.webhooks import compute_webhook_signature

    bad = await client.post("/v1/webhooks/n8n", json={"event": "lead"})
    assert bad.status_code == 401

    settings = deps.get_settings()
    raw = json.dumps({"event": "lead"}).encode("utf-8")
    now_ts = str(int(time.time()))
    valid_sig = compute_webhook_signature(settings.n8n_webhook_secret, now_ts, raw)

    # Expired timestamp must be rejected
    old_ts = str(int(time.time()) - settings.webhook_max_skew_seconds - 60)
    old_sig = compute_webhook_signature(settings.n8n_webhook_secret, old_ts, raw)
    expired = await client.post(
        "/v1/webhooks/n8n",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Webhook-Timestamp": old_ts,
            "X-Webhook-Signature": f"sha256={old_sig}",
        },
    )
    assert expired.status_code == 401

    ok = await client.post(
        "/v1/webhooks/n8n",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Webhook-Timestamp": now_ts,
            "X-Webhook-Signature": f"sha256={valid_sig}",
        },
    )
    assert ok.status_code == 200
    assert ok.json() == {"status": "received", "event": "lead"}


# --- Tools & Research Concurrency ---


async def test_web_search_handles_http_error(monkeypatch):
    monkeypatch.setattr(web_search.get_settings(), "tavily_api_key", "tvly-test-key")

    class FailingClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *args, **kwargs):
            raise httpx.ConnectError("network down")

    monkeypatch.setattr(web_search.httpx, "AsyncClient", FailingClient)
    assert await web_search.web_search("acme") == []


async def test_research_agent_runs_rag_and_ddg_concurrently(monkeypatch):
    start_times: dict[str, float] = {}

    async def slow_rag(query: str):
        start_times["rag"] = time.monotonic()
        await asyncio.sleep(0.05)
        return [{"source": "playbook", "content": "info"}]

    async def slow_ddg(query: str):
        start_times["ddg"] = time.monotonic()
        await asyncio.sleep(0.05)
        return [{"title": "Acme", "url": "https://acme.example", "content": "overview"}]

    fallback_mock = AsyncMock(return_value=[])
    monkeypatch.setattr(research_agent, "hybrid_corporate_search", slow_rag)
    monkeypatch.setattr(research_agent, "search_via_duckduckgo", slow_ddg)
    monkeypatch.setattr(research_agent, "web_search", fallback_mock)

    result = await research_agent.run(
        {"payload": {"company_name": "Acme", "website": "https://acme.example"}, "log": []}
    )
    assert abs(start_times["rag"] - start_times["ddg"]) < 0.04
    assert result["research_notes"][0]["external_duckduckgo_snippets"]
    fallback_mock.assert_not_awaited()
