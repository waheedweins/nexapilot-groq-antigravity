"""Campaign, prospect discovery, qualification, suppression, and approval-gated outreach API."""

import uuid
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, verify_auth0_token
from app.core.output_guardrails import walk_and_sanitize
from app.database.models import (
    AuditEvent,
    Campaign,
    Contact,
    ICPProfile,
    OutreachMessage,
    Prospect,
    Suppression,
)
from app.services.outreach import (
    build_idempotency_key,
    generate_draft_content,
    send_approved_message,
)
from app.services.prospect_discovery import discover_and_store_prospects

router = APIRouter(
    prefix="/v1/campaigns",
    tags=["campaigns"],
    dependencies=[Depends(verify_auth0_token)],
)


def _owner_sub(token_payload: dict) -> str:
    sub = str(token_payload.get("sub", "")).strip()
    if not sub:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token is missing required 'sub' claim.",
        )
    return sub


async def _get_owned_campaign(
    db: AsyncSession, campaign_id: uuid.UUID, owner_sub: str
) -> Campaign:
    result = await db.execute(
        select(Campaign).where(
            Campaign.id == campaign_id,
            Campaign.owner_sub == owner_sub,
        )
    )
    campaign = result.scalar_one_or_none()
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found.")
    return campaign


# --- Request Schemas ---


class ICPInput(BaseModel):
    target_industries: list[str] = Field(default_factory=list)
    target_locations: list[str] = Field(default_factory=list)
    min_employees: int | None = Field(default=None, ge=1)
    max_employees: int | None = Field(default=None, ge=1)
    intent_keywords: list[str] = Field(default_factory=list)
    disqualifiers: list[str] = Field(default_factory=list)


class CampaignCreateRequest(BaseModel):
    campaign_name: str = Field(min_length=2, max_length=255)
    industry: str = Field(min_length=2, max_length=128)
    location: str = Field(min_length=2, max_length=128)
    min_employees: int | None = Field(default=None, ge=1)
    max_employees: int | None = Field(default=None, ge=1)
    target_count: int = Field(default=25, ge=1, le=200)
    objective: str | None = Field(default=None, max_length=2000)
    icp: ICPInput | None = None


class GenerateOutreachRequest(BaseModel):
    channel: Literal["email", "whatsapp"] = "email"
    min_score_label: Literal["hot", "warm", "cold"] = "warm"
    limit: int = Field(default=20, ge=1, le=100)


class SuppressionCreateRequest(BaseModel):
    channel: Literal["email", "whatsapp", "all"] = "all"
    value: str = Field(min_length=3, max_length=255)
    reason: str | None = Field(default=None, max_length=255)


# --- Endpoints ---


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_campaign(
    body: CampaignCreateRequest,
    db: AsyncSession = Depends(get_db),
    token_payload: dict = Depends(verify_auth0_token),
) -> dict:
    owner_sub = _owner_sub(token_payload)
    campaign = Campaign(
        owner_sub=owner_sub,
        name=body.campaign_name,
        industry=body.industry,
        location=body.location,
        min_employees=body.min_employees,
        max_employees=body.max_employees,
        target_count=body.target_count,
        objective=body.objective,
        status="active",
    )
    db.add(campaign)
    await db.flush()

    icp_data = body.icp or ICPInput(
        target_industries=[body.industry],
        target_locations=[body.location],
        min_employees=body.min_employees,
        max_employees=body.max_employees,
    )
    db.add(
        ICPProfile(
            campaign_id=campaign.id,
            target_industries=icp_data.target_industries or [body.industry],
            target_locations=icp_data.target_locations or [body.location],
            min_employees=icp_data.min_employees,
            max_employees=icp_data.max_employees,
            intent_keywords=icp_data.intent_keywords,
            disqualifiers=icp_data.disqualifiers,
        )
    )
    db.add(
        AuditEvent(
            owner_sub=owner_sub,
            entity_type="campaign",
            entity_id=str(campaign.id),
            action="create_campaign",
            status="executed",
            details={"name": campaign.name, "industry": campaign.industry},
        )
    )
    await db.commit()
    return {
        "id": str(campaign.id),
        "name": campaign.name,
        "industry": campaign.industry,
        "location": campaign.location,
        "target_count": campaign.target_count,
        "status": campaign.status,
    }


@router.get("")
async def list_campaigns(
    db: AsyncSession = Depends(get_db),
    token_payload: dict = Depends(verify_auth0_token),
) -> list[dict]:
    owner_sub = _owner_sub(token_payload)
    rows = (
        await db.execute(
            select(Campaign)
            .where(Campaign.owner_sub == owner_sub)
            .order_by(Campaign.created_at.desc())
        )
    ).scalars().all()
    return [
        {
            "id": str(c.id),
            "name": c.name,
            "industry": c.industry,
            "location": c.location,
            "target_count": c.target_count,
            "status": c.status,
        }
        for c in rows
    ]


@router.post("/suppressions", status_code=status.HTTP_201_CREATED)
async def add_suppression(
    body: SuppressionCreateRequest,
    db: AsyncSession = Depends(get_db),
    token_payload: dict = Depends(verify_auth0_token),
) -> dict:
    owner_sub = _owner_sub(token_payload)
    norm_val = body.value.strip().lower()
    existing = (
        await db.execute(
            select(Suppression).where(
                Suppression.owner_sub == owner_sub,
                Suppression.channel == body.channel,
                Suppression.value == norm_val,
            )
        )
    ).scalar_one_or_none()
    if existing:
        return {
            "id": str(existing.id),
            "channel": existing.channel,
            "value": existing.value,
            "status": "already_exists",
        }

    entry = Suppression(
        owner_sub=owner_sub,
        channel=body.channel,
        value=norm_val,
        reason=body.reason,
    )
    db.add(entry)
    await db.commit()
    return {
        "id": str(entry.id),
        "channel": entry.channel,
        "value": entry.value,
        "status": "suppressed",
    }


@router.get("/suppressions")
async def list_suppressions(
    db: AsyncSession = Depends(get_db),
    token_payload: dict = Depends(verify_auth0_token),
) -> list[dict]:
    owner_sub = _owner_sub(token_payload)
    rows = (
        await db.execute(
            select(Suppression)
            .where(Suppression.owner_sub == owner_sub)
            .order_by(Suppression.created_at.desc())
        )
    ).scalars().all()
    return [
        {"id": str(r.id), "channel": r.channel, "value": r.value, "reason": r.reason}
        for r in rows
    ]


@router.get("/{campaign_id}")
async def get_campaign(
    campaign_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    token_payload: dict = Depends(verify_auth0_token),
) -> dict:
    owner_sub = _owner_sub(token_payload)
    campaign = await _get_owned_campaign(db, campaign_id, owner_sub)

    prospect_counts = dict(
        (
            await db.execute(
                select(Prospect.score_label, func.count(Prospect.id))
                .where(Prospect.campaign_id == campaign.id)
                .group_by(Prospect.score_label)
            )
        ).all()
    )
    msg_counts = dict(
        (
            await db.execute(
                select(OutreachMessage.status, func.count(OutreachMessage.id))
                .where(OutreachMessage.campaign_id == campaign.id)
                .group_by(OutreachMessage.status)
            )
        ).all()
    )
    total_prospects = sum(prospect_counts.values())

    return {
        "id": str(campaign.id),
        "name": campaign.name,
        "industry": campaign.industry,
        "location": campaign.location,
        "target_count": campaign.target_count,
        "status": campaign.status,
        "metrics": {
            "discovered": total_prospects,
            "hot": prospect_counts.get("hot", 0),
            "warm": prospect_counts.get("warm", 0),
            "cold": prospect_counts.get("cold", 0),
            "messages_pending_approval": msg_counts.get("pending_approval", 0),
            "messages_sent": msg_counts.get("sent", 0),
        },
    }


@router.post("/{campaign_id}/discover")
async def discover_prospects(
    campaign_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    token_payload: dict = Depends(verify_auth0_token),
) -> dict:
    owner_sub = _owner_sub(token_payload)
    campaign = await _get_owned_campaign(db, campaign_id, owner_sub)
    icp = (
        await db.execute(select(ICPProfile).where(ICPProfile.campaign_id == campaign.id))
    ).scalar_one_or_none()
    return await discover_and_store_prospects(db, campaign, icp=icp)


@router.get("/{campaign_id}/prospects")
async def list_prospects(
    campaign_id: uuid.UUID,
    score: Literal["hot", "warm", "cold"] | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    token_payload: dict = Depends(verify_auth0_token),
) -> list[dict]:
    owner_sub = _owner_sub(token_payload)
    campaign = await _get_owned_campaign(db, campaign_id, owner_sub)

    query = select(Prospect).where(Prospect.campaign_id == campaign.id)
    if score:
        query = query.where(Prospect.score_label == score)
    query = query.order_by(Prospect.score_points.desc())

    prospects = (await db.execute(query)).scalars().all()
    return [
        {
            "id": str(p.id),
            "company_name": p.company_name,
            "domain": p.domain,
            "website": p.website,
            "industry": p.industry,
            "location": p.location,
            "employee_count": p.employee_count,
            "status": p.status,
            "score_points": p.score_points,
            "score_label": p.score_label,
            "score_breakdown": p.score_breakdown,
            "score_reasoning": walk_and_sanitize(p.score_reasoning),
        }
        for p in prospects
    ]


@router.post("/{campaign_id}/outreach/generate")
async def generate_outreach_drafts(
    campaign_id: uuid.UUID,
    body: GenerateOutreachRequest,
    db: AsyncSession = Depends(get_db),
    token_payload: dict = Depends(verify_auth0_token),
) -> dict:
    owner_sub = _owner_sub(token_payload)
    campaign = await _get_owned_campaign(db, campaign_id, owner_sub)

    allowed_labels = {
        "hot": ["hot"],
        "warm": ["hot", "warm"],
        "cold": ["hot", "warm", "cold"],
    }[body.min_score_label]

    prospects = (
        await db.execute(
            select(Prospect)
            .where(
                Prospect.campaign_id == campaign.id,
                Prospect.score_label.in_(allowed_labels),
            )
            .order_by(Prospect.score_points.desc())
            .limit(body.limit)
        )
    ).scalars().all()

    created_ids: list[str] = []
    skipped_existing = 0

    for prospect in prospects:
        contact = (
            await db.execute(
                select(Contact)
                .where(Contact.prospect_id == prospect.id)
                .order_by(Contact.created_at.asc())
            )
        ).scalars().first()

        recipient = None
        if contact:
            recipient = contact.email if body.channel == "email" else contact.phone

        idem_key = build_idempotency_key(
            str(campaign.id), str(prospect.id), body.channel, 1, recipient
        )
        exists = (
            await db.execute(
                select(OutreachMessage.id).where(
                    OutreachMessage.idempotency_key == idem_key
                )
            )
        ).scalar_one_or_none()
        if exists:
            skipped_existing += 1
            continue

        subject, draft_body = await generate_draft_content(
            campaign=campaign,
            prospect=prospect,
            contact=contact,
            channel=body.channel,
        )
        msg = OutreachMessage(
            campaign_id=campaign.id,
            prospect_id=prospect.id,
            contact_id=contact.id if contact else None,
            step_number=1,
            channel=body.channel,
            recipient=recipient,
            subject=subject,
            body=draft_body,
            status="pending_approval",
            idempotency_key=idem_key,
        )
        db.add(msg)
        await db.flush()
        created_ids.append(str(msg.id))

    await db.commit()
    return {
        "created": len(created_ids),
        "skipped_existing": skipped_existing,
        "message_ids": created_ids,
        "status": "pending_approval",
    }


@router.get("/{campaign_id}/outreach")
async def list_outreach_messages(
    campaign_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    token_payload: dict = Depends(verify_auth0_token),
) -> list[dict]:
    owner_sub = _owner_sub(token_payload)
    campaign = await _get_owned_campaign(db, campaign_id, owner_sub)

    messages = (
        await db.execute(
            select(OutreachMessage)
            .where(OutreachMessage.campaign_id == campaign.id)
            .order_by(OutreachMessage.created_at.desc())
        )
    ).scalars().all()

    return [
        {
            "id": str(m.id),
            "prospect_id": str(m.prospect_id),
            "channel": m.channel,
            "recipient": m.recipient,
            "subject": m.subject,
            "body": walk_and_sanitize(m.body),
            "status": m.status,
            "provider_message_id": m.provider_message_id,
            "error_message": m.error_message,
        }
        for m in messages
    ]


async def _get_owned_message(
    db: AsyncSession, message_id: uuid.UUID, owner_sub: str
) -> OutreachMessage:
    result = await db.execute(
        select(OutreachMessage)
        .join(Campaign, Campaign.id == OutreachMessage.campaign_id)
        .where(OutreachMessage.id == message_id, Campaign.owner_sub == owner_sub)
    )
    msg = result.scalar_one_or_none()
    if msg is None:
        raise HTTPException(status_code=404, detail="Outreach message not found.")
    return msg


@router.post("/outreach/{message_id}/approve")
async def approve_outreach_message(
    message_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    token_payload: dict = Depends(verify_auth0_token),
) -> dict:
    owner_sub = _owner_sub(token_payload)
    msg = await _get_owned_message(db, message_id, owner_sub)
    if msg.status != "pending_approval":
        raise HTTPException(
            status_code=409,
            detail=f"Cannot approve message in status '{msg.status}'.",
        )
    msg.status = "approved"
    msg.approved_by = owner_sub
    msg.approved_at = datetime.now(UTC)
    db.add(
        AuditEvent(
            owner_sub=owner_sub,
            entity_type="outreach_message",
            entity_id=str(msg.id),
            action="approve",
            status="approved",
        )
    )
    await db.commit()
    return {"message_id": str(msg.id), "status": msg.status}


@router.post("/outreach/{message_id}/reject")
async def reject_outreach_message(
    message_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    token_payload: dict = Depends(verify_auth0_token),
) -> dict:
    owner_sub = _owner_sub(token_payload)
    msg = await _get_owned_message(db, message_id, owner_sub)
    if msg.status in ("sent", "delivered"):
        raise HTTPException(
            status_code=409,
            detail="Cannot reject a message that has already been sent.",
        )
    msg.status = "cancelled"
    db.add(
        AuditEvent(
            owner_sub=owner_sub,
            entity_type="outreach_message",
            entity_id=str(msg.id),
            action="reject",
            status="cancelled",
        )
    )
    await db.commit()
    return {"message_id": str(msg.id), "status": msg.status}


@router.post("/outreach/{message_id}/send")
async def send_outreach_message(
    message_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    token_payload: dict = Depends(verify_auth0_token),
) -> dict:
    owner_sub = _owner_sub(token_payload)
    msg = await _get_owned_message(db, message_id, owner_sub)
    try:
        return await send_approved_message(db, message=msg, owner_sub=owner_sub)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
