"""End-to-end tests for NexaPilot Groq lead-generation & approval-gated outreach platform."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.agents import ops_agent, research_agent
from app.api.routers import campaigns as campaigns_router
from app.config import get_settings
from app.core import cache, guardrails
from app.core.scoring import calculate_lead_score
from app.database import session as db_session
from app.database.models import (
    AuditEvent,
    Campaign,
    Lead,
    LeadSource,
    OutreachMessage,
    PromptCache,
    Prospect,
    SendAttempt,
)
from app.schemas import DiscoveredContact, DiscoveredProspect
from app.services.outreach import SendResult, send_approved_message
from app.services.prospect_discovery import discover_and_store_prospects

API_HEADERS = {"X-API-Key": "test-api-key"}
OTHER_USER_HEADERS = {"Authorization": "Bearer other-tenant-token"}


# --- Deterministic 100-Point Scoring ---


def test_scoring_hot_warm_cold_and_disqualifier():
    hot = calculate_lead_score(
        website="https://solartech.pk",
        industry="Solar Energy",
        location="Lahore, Pakistan",
        employee_count=120,
        contact_email="ceo@solartech.pk",
        email_verified=True,
        evidence_text="Fast-growing enterprise investing in AI automation",
        target_industries=["Solar Energy"],
        target_locations=["Pakistan"],
        min_employees=10,
        max_employees=500,
    )
    assert hot.score_points == 100
    assert hot.score_label == "hot"

    warm = calculate_lead_score(
        website="https://midcorp.pk",
        industry="Solar Energy",
        location="Karachi, Pakistan",
        target_industries=["Solar Energy"],
        target_locations=["Pakistan"],
    )
    assert 45 <= warm.score_points <= 74
    assert warm.score_label == "warm"

    cold = calculate_lead_score(
        website="",
        industry="Bakery",
        location="Unknown",
        target_industries=["Solar Energy"],
        target_locations=["Pakistan"],
    )
    assert cold.score_points < 45
    assert cold.score_label == "cold"

    disqualified = calculate_lead_score(
        website="https://bad.pk",
        industry="Solar Energy",
        evidence_text="This is a spam test directory listing",
        target_industries=["Solar Energy"],
        disqualifiers=["directory listing"],
    )
    assert disqualified.score_points == 0
    assert disqualified.score_label == "cold"


# --- Real Ops Agent Handlers ---


async def test_ops_agent_log_lead_persists_db_and_audit():
    state = {
        "owner_sub": "user-123",
        "payload": {
            "company_name": "Helios Solar",
            "website": "https://helios.pk",
            "action": "log_lead",
        },
        "lead_score": "hot",
        "lead_score_points": 88,
        "lead_score_breakdown": {"target_industry": 25},
        "lead_reasoning": "Strong ICP match",
        "research_notes": [],
        "log": [],
    }
    res = await ops_agent.run(state)
    assert res["ops_result"]["status"] == "executed"
    assert res["ops_result"]["lead_id"]

    async with db_session.AsyncSessionLocal() as db:
        leads = (await db.execute(select(Lead))).scalars().all()
        assert len(leads) == 1
        assert leads[0].company_name == "Helios Solar"
        assert leads[0].owner_sub == "user-123"

        audits = (await db.execute(select(AuditEvent))).scalars().all()
        assert any(a.action == "log_lead" and a.status == "executed" for a in audits)


async def test_ops_agent_slack_honest_status(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "slack_webhook_url", "")
    res_skip = await ops_agent.run(
        {"payload": {"company_name": "Acme", "action": "notify_slack_summary"}, "log": []}
    )
    assert res_skip["ops_result"]["status"] == "skipped"


# --- Security: Ownership, Fail-Closed Guardrail, Enqueue Failure, Cache TTL ---


async def test_session_ownership_isolation(client):
    create = await client.post(
        "/v1/agents/invoke",
        headers=API_HEADERS,
        json={"task_type": "research_only", "payload": {"topic": "solar"}},
    )
    assert create.status_code == 200
    session_id = create.json()["session_id"]

    # Owner can access
    ok = await client.get(f"/v1/agents/sessions/{session_id}", headers=API_HEADERS)
    assert ok.status_code == 200

    # Different authenticated user cannot access
    denied = await client.get(
        f"/v1/agents/sessions/{session_id}", headers=OTHER_USER_HEADERS
    )
    assert denied.status_code == 404


async def test_enqueue_failure_marks_session_failed(client, monkeypatch):
    from app.main import app

    class BrokenPool:
        async def enqueue_job(self, *args, **kwargs):
            raise RuntimeError("Redis connection lost")

    orig_pool = app.state.arq_pool
    app.state.arq_pool = BrokenPool()
    try:
        res = await client.post(
            "/v1/agents/invoke",
            headers=API_HEADERS,
            json={"task_type": "lead_qualification", "payload": {"company_name": "Acme"}},
        )
        assert res.status_code == 503
    finally:
        app.state.arq_pool = orig_pool

    async with db_session.AsyncSessionLocal() as db:
        from app.database.models import AgentSession

        sessions = (await db.execute(select(AgentSession))).scalars().all()
        assert len(sessions) == 1
        assert sessions[0].status == "failed"


async def test_cache_ttl_expiration():
    async with db_session.AsyncSessionLocal() as db:
        payload = {"company_name": "TTL Corp"}
        await cache.set_cached_response(
            db, "lead_qualification", payload, {"ok": True}, ttl_seconds=60
        )
        assert await cache.get_cached_response(db, "lead_qualification", payload) == {
            "ok": True
        }

        prompt_hash = cache.generate_prompt_hash("lead_qualification", payload)
        row = (
            await db.execute(
                select(PromptCache).where(PromptCache.prompt_hash == prompt_hash)
            )
        ).scalar_one()
        row.expires_at = datetime.now(UTC) - timedelta(seconds=5)
        await db.commit()

        assert await cache.get_cached_response(db, "lead_qualification", payload) is None


async def test_guardrail_fail_closed_returns_503(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "is_test", False)
    monkeypatch.setattr(settings, "guardrail_fail_closed", True)

    def broken_llm():
        raise RuntimeError("Groq firewall down")

    monkeypatch.setattr(guardrails, "get_fast_llm", broken_llm)
    with pytest.raises(HTTPException) as exc:
        await guardrails.validate_input_guardrail({"note": "hello world"})
    assert exc.value.status_code == 503


# --- Research Agent Structured Output & Quality Fallback ---


async def test_research_agent_triggers_tavily_on_low_quality_ddg(monkeypatch):
    async def empty_rag(query: str):
        return []

    async def low_quality_ddg(query: str):
        return [{"title": "No URL", "url": None, "content": ""}]

    async def good_tavily(query: str):
        return [{"title": "SolarTech", "url": "https://solartech.pk", "content": "Solar EPC"}]

    monkeypatch.setattr(research_agent, "hybrid_corporate_search", empty_rag)
    monkeypatch.setattr(research_agent, "search_via_duckduckgo", low_quality_ddg)
    monkeypatch.setattr(research_agent, "web_search", good_tavily)

    res = await research_agent.run(
        {"payload": {"company_name": "SolarTech", "website": "https://solartech.pk"}, "log": []}
    )
    note = res["research_notes"][0]
    assert note["domain"] == "solartech.pk"
    assert len(note["sources"]) == 1
    assert note["sources"][0]["source_type"] == "tavily"


# --- Campaign Discovery, Deduplication & Approval-Gated Outreach Lifecycle ---


async def test_campaign_discovery_dedup_and_outreach_lifecycle(client, monkeypatch):
    # 1. Create campaign
    c_res = await client.post(
        "/v1/campaigns",
        headers=API_HEADERS,
        json={
            "campaign_name": "Solar Companies Pakistan",
            "industry": "Solar Energy",
            "location": "Pakistan",
            "min_employees": 10,
            "max_employees": 500,
            "target_count": 10,
            "objective": "Offer AI workflow automation",
        },
    )
    assert c_res.status_code == 201
    campaign_id = c_res.json()["id"]

    # Other user cannot view campaign
    assert (
        await client.get(f"/v1/campaigns/{campaign_id}", headers=OTHER_USER_HEADERS)
    ).status_code == 404

    # 2. Fake discovery provider returning 2 unique + 1 duplicate domain
    class FakeProvider:
        name = "fake_b2b"

        async def discover(self, **kwargs):
            return [
                DiscoveredProspect(
                    company_name="SunPeak Energy",
                    domain="www.SunPeak.pk",
                    website="https://www.sunpeak.pk",
                    industry="Solar Energy",
                    location="Lahore, Pakistan",
                    employee_count=120,
                    source_type="fake_b2b",
                    source_url="https://fake.example/1",
                    raw_snippet="Solar expansion with AI automation",
                    contacts=[
                        DiscoveredContact(
                            full_name="Ali Khan",
                            job_title="Head of Ops",
                            email="ali@sunpeak.pk",
                            email_verification_status="verified",
                        )
                    ],
                ),
                DiscoveredProspect(
                    company_name="SunPeak Duplicate",
                    domain="sunpeak.pk",
                    website="https://sunpeak.pk",
                    industry="Solar Energy",
                    location="Lahore, Pakistan",
                ),
                DiscoveredProspect(
                    company_name="Small Solar",
                    domain="smallsolar.pk",
                    website="https://smallsolar.pk",
                    industry="Solar Energy",
                    location="Karachi, Pakistan",
                    contacts=[
                        DiscoveredContact(
                            full_name="Sara Ahmed",
                            email="sara@smallsolar.pk",
                            email_verification_status="unverified",
                        )
                    ],
                ),
            ]

    async def fake_discover_store(db, campaign, icp=None, provider=None):
        return await discover_and_store_prospects(
            db, campaign, icp=icp, provider=FakeProvider()
        )

    monkeypatch.setattr(campaigns_router, "discover_and_store_prospects", fake_discover_store)

    d_res = await client.post(f"/v1/campaigns/{campaign_id}/discover", headers=API_HEADERS)
    assert d_res.status_code == 200
    d_body = d_res.json()
    assert d_body["created"] == 2
    assert d_body["duplicates_skipped"] == 1
    assert d_body["qualified_hot"] == 1

    # Verify LeadSource provenance stored
    async with db_session.AsyncSessionLocal() as db:
        assert len((await db.execute(select(Prospect))).scalars().all()) == 2
        assert len((await db.execute(select(LeadSource))).scalars().all()) == 2

    # 3. Generate drafts (always pending_approval)
    gen_res = await client.post(
        f"/v1/campaigns/{campaign_id}/outreach/generate",
        headers=API_HEADERS,
        json={"channel": "email", "min_score_label": "warm"},
    )
    assert gen_res.status_code == 200
    assert gen_res.json()["created"] == 2
    msg_ids = gen_res.json()["message_ids"]
    msg1_id, msg2_id = msg_ids[0], msg_ids[1]

    # Sending before approval must fail with 409
    premature = await client.post(
        f"/v1/campaigns/outreach/{msg1_id}/send", headers=API_HEADERS
    )
    assert premature.status_code == 409

    # 4. Approve msg1, suppress msg2 recipient
    app1 = await client.post(
        f"/v1/campaigns/outreach/{msg1_id}/approve", headers=API_HEADERS
    )
    assert app1.status_code == 200
    assert app1.json()["status"] == "approved"

    app2 = await client.post(
        f"/v1/campaigns/outreach/{msg2_id}/approve", headers=API_HEADERS
    )
    assert app2.status_code == 200

    await client.post(
        "/v1/campaigns/suppressions",
        headers=API_HEADERS,
        json={"channel": "email", "value": "sara@smallsolar.pk", "reason": "unsubscribed"},
    )

    # 5. Send msg1 with fake provider -> sent once; retry -> idempotent_skip
    send_calls = 0

    class FakeEmailProvider:
        name = "fake_email"

        async def send(self, **kwargs):
            nonlocal send_calls
            send_calls += 1
            return SendResult(
                provider=self.name,
                accepted=True,
                provider_message_id="msg-ext-001",
                response_payload={"status_code": 202},
            )

    import uuid as _uuid

    async with db_session.AsyncSessionLocal() as db:
        m1 = (
            await db.execute(
                select(OutreachMessage).where(OutreachMessage.id == _uuid.UUID(msg1_id))
            )
        ).scalar_one()
        first = await send_approved_message(
            db, message=m1, owner_sub="test-api-key-user", provider=FakeEmailProvider()
        )
        second = await send_approved_message(
            db, message=m1, owner_sub="test-api-key-user", provider=FakeEmailProvider()
        )
        assert first["status"] == "sent"
        assert second["idempotent_skip"] is True
        assert send_calls == 1

        # Suppressed recipient must be cancelled, never sent
        m2 = (
            await db.execute(
                select(OutreachMessage).where(OutreachMessage.id == _uuid.UUID(msg2_id))
            )
        ).scalar_one()
        sup = await send_approved_message(
            db, message=m2, owner_sub="test-api-key-user", provider=FakeEmailProvider()
        )
        assert sup["status"] == "cancelled"
        assert send_calls == 1

        assert len((await db.execute(select(SendAttempt))).scalars().all()) == 1

    # Verify campaign metrics endpoint reflects real persisted state
    metrics_res = await client.get(f"/v1/campaigns/{campaign_id}", headers=API_HEADERS)
    assert metrics_res.status_code == 200
    assert metrics_res.json()["metrics"]["discovered"] == 2
    assert metrics_res.json()["metrics"]["messages_sent"] == 1
    assert len((await db.execute(select(Campaign))).scalars().all()) == 1
