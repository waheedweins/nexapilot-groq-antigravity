"""Approval-gated outreach message generation and idempotent delivery engine."""

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.guardrails import wrap_untrusted_text
from app.core.llm import call_lite_llm
from app.database.models import (
    AuditEvent,
    Campaign,
    Contact,
    OutreachMessage,
    Prospect,
    SendAttempt,
    Suppression,
)
from app.logging_config import get_logger

logger = get_logger(__name__)


@dataclass
class SendResult:
    provider: str
    accepted: bool
    provider_message_id: str | None = None
    response_payload: dict | None = None
    error_message: str | None = None


class OutreachProvider(Protocol):
    name: str

    async def send(
        self,
        *,
        recipient: str,
        subject: str | None,
        body: str,
        idempotency_key: str,
    ) -> SendResult: ...


class SendGridEmailProvider:
    """Sends email via SendGrid v3 Mail Send API when configured."""

    name = "sendgrid"
    ENDPOINT = "https://api.sendgrid.com/v3/mail/send"

    async def send(
        self,
        *,
        recipient: str,
        subject: str | None,
        body: str,
        idempotency_key: str,
    ) -> SendResult:
        settings = get_settings()
        if not settings.sendgrid_api_key or not settings.sendgrid_from_email:
            return SendResult(
                provider=self.name,
                accepted=False,
                error_message="SendGrid is not configured (missing API key or from email).",
            )

        payload = {
            "personalizations": [{"to": [{"email": recipient}]}],
            "from": {"email": settings.sendgrid_from_email},
            "subject": subject or "Quick question",
            "content": [{"type": "text/plain", "value": body}],
            "custom_args": {"idempotency_key": idempotency_key},
        }
        headers = {
            "Authorization": f"Bearer {settings.sendgrid_api_key}",
            "Content-Type": "application/json",
        }

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                res = await client.post(self.ENDPOINT, json=payload, headers=headers)
            if 200 <= res.status_code < 300:
                return SendResult(
                    provider=self.name,
                    accepted=True,
                    provider_message_id=res.headers.get("X-Message-Id"),
                    response_payload={"status_code": res.status_code},
                )
            return SendResult(
                provider=self.name,
                accepted=False,
                response_payload={"status_code": res.status_code, "body": res.text[:500]},
                error_message=f"SendGrid returned HTTP {res.status_code}",
            )
        except httpx.HTTPError as e:
            return SendResult(
                provider=self.name,
                accepted=False,
                error_message=str(e),
            )


class WhatsAppCloudProvider:
    """Sends messages via Meta WhatsApp Business Cloud API when configured."""

    name = "whatsapp_cloud"

    async def send(
        self,
        *,
        recipient: str,
        subject: str | None,
        body: str,
        idempotency_key: str,
    ) -> SendResult:
        settings = get_settings()
        if not settings.whatsapp_access_token or not settings.whatsapp_phone_number_id:
            return SendResult(
                provider=self.name,
                accepted=False,
                error_message=(
                    "WhatsApp Cloud API is not configured "
                    "(missing access token or phone number ID)."
                ),
            )

        url = (
            f"https://graph.facebook.com/v20.0/"
            f"{settings.whatsapp_phone_number_id}/messages"
        )
        headers = {
            "Authorization": f"Bearer {settings.whatsapp_access_token}",
            "Content-Type": "application/json",
        }
        payload = {
            "messaging_product": "whatsapp",
            "to": recipient,
            "type": "text",
            "text": {"body": body},
        }
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                res = await client.post(url, json=payload, headers=headers)
            data = res.json() if res.content else {}
            if 200 <= res.status_code < 300:
                messages = data.get("messages", [])
                msg_id = messages[0].get("id") if messages else None
                return SendResult(
                    provider=self.name,
                    accepted=True,
                    provider_message_id=msg_id,
                    response_payload={"status_code": res.status_code},
                )
            return SendResult(
                provider=self.name,
                accepted=False,
                response_payload={"status_code": res.status_code, "body": str(data)[:500]},
                error_message=f"WhatsApp API returned HTTP {res.status_code}",
            )
        except (httpx.HTTPError, ValueError) as e:
            return SendResult(
                provider=self.name,
                accepted=False,
                error_message=str(e),
            )


def get_default_provider(channel: str) -> OutreachProvider:
    if channel == "whatsapp":
        return WhatsAppCloudProvider()
    return SendGridEmailProvider()


def build_idempotency_key(
    campaign_id: str,
    prospect_id: str,
    channel: str,
    step_number: int,
    recipient: str | None,
) -> str:
    raw = f"{campaign_id}:{prospect_id}:{channel}:{step_number}:{(recipient or '').lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def generate_draft_content(
    *,
    campaign: Campaign,
    prospect: Prospect,
    contact: Contact | None,
    channel: str,
) -> tuple[str | None, str]:
    """Generates a personalized outreach draft using Groq with deterministic fallback."""
    settings = get_settings()
    greeting = (
        f"Hi {contact.full_name.split()[0]},"
        if contact and contact.full_name
        else "Hi team,"
    )
    objective = campaign.objective or f"help {campaign.industry} teams automate operations"
    default_subject = f"Idea for {prospect.company_name}"
    default_body = (
        f"{greeting}\n\n"
        f"I came across {prospect.company_name} while researching {campaign.industry} "
        f"businesses in {campaign.location}. We help teams {objective}.\n\n"
        "Would you be open to a brief 15-minute intro next week?\n\n"
        "Best regards,\nNexaPilot Team"
    )

    if settings.llm_provider.lower() == "groq" and not settings.is_test:
        try:
            untrusted = wrap_untrusted_text(
                "prospect",
                f"Company: {prospect.company_name}\n"
                f"Website: {prospect.website}\n"
                f"Industry: {prospect.industry}\n"
                f"Location: {prospect.location}\n"
                f"Research: {prospect.research_summary}",
            )
            prompt = (
                f"Write a concise, respectful B2B {channel} outreach message "
                f"(under 120 words). Objective: {objective}. "
                "Do not fabricate facts. Include a clear opt-out line if email.\n\n"
                f"{untrusted}"
            )
            generated = await call_lite_llm(
                prompt,
                system_instruction="You write concise, honest B2B outreach drafts.",
                use_fast=False,
            )
            subject = default_subject if channel == "email" else None
            return subject, generated.strip() or default_body
        except Exception as e:
            logger.warning("outreach_generation_fallback", error=str(e))

    return (default_subject if channel == "email" else None), default_body


async def is_suppressed(
    db: AsyncSession,
    *,
    owner_sub: str,
    channel: str,
    recipient: str | None,
    contact: Contact | None = None,
) -> bool:
    if contact and contact.opted_out:
        return True
    if not recipient:
        return False
    norm_val = recipient.strip().lower()
    result = await db.execute(
        select(Suppression.id).where(
            Suppression.owner_sub == owner_sub,
            Suppression.value == norm_val,
            or_(Suppression.channel == channel, Suppression.channel == "all"),
        )
    )
    return result.scalar_one_or_none() is not None


async def send_approved_message(
    db: AsyncSession,
    *,
    message: OutreachMessage,
    owner_sub: str,
    provider: OutreachProvider | None = None,
) -> dict:
    """Sends an approved message with suppression checks, idempotency, and audit logging."""
    # Idempotency guard: never re-send a message already accepted/delivered.
    if message.status in ("sent", "delivered") or message.provider_message_id:
        return {
            "message_id": str(message.id),
            "status": message.status,
            "idempotent_skip": True,
            "provider_message_id": message.provider_message_id,
        }

    if message.status != "approved":
        raise ValueError(
            f"Message must be in 'approved' status before sending (got '{message.status}')."
        )

    if not message.recipient:
        message.status = "failed"
        message.error_message = "Recipient address is missing."
        await db.commit()
        return {"message_id": str(message.id), "status": "failed", "error": message.error_message}

    contact = None
    if message.contact_id:
        contact = (
            await db.execute(select(Contact).where(Contact.id == message.contact_id))
        ).scalar_one_or_none()

    if await is_suppressed(
        db,
        owner_sub=owner_sub,
        channel=message.channel,
        recipient=message.recipient,
        contact=contact,
    ):
        message.status = "cancelled"
        message.error_message = "Recipient is on the suppression / opt-out list."
        db.add(
            AuditEvent(
                owner_sub=owner_sub,
                entity_type="outreach_message",
                entity_id=str(message.id),
                action="send_cancelled_suppressed",
                status="cancelled",
                details={"recipient": message.recipient, "channel": message.channel},
            )
        )
        await db.commit()
        return {
            "message_id": str(message.id),
            "status": "cancelled",
            "reason": message.error_message,
        }

    message.status = "executing"
    await db.flush()

    active_provider = provider or get_default_provider(message.channel)
    result = await active_provider.send(
        recipient=message.recipient,
        subject=message.subject,
        body=message.body,
        idempotency_key=message.idempotency_key,
    )

    attempt = SendAttempt(
        message_id=message.id,
        provider=result.provider,
        status="sent" if result.accepted else "failed",
        provider_message_id=result.provider_message_id,
        response_payload=result.response_payload or {},
        error_message=result.error_message,
    )
    db.add(attempt)

    if result.accepted:
        message.status = "sent"
        message.provider_message_id = result.provider_message_id
        message.sent_at = datetime.now(UTC)
        message.error_message = None
    else:
        message.status = "failed"
        message.error_message = result.error_message

    db.add(
        AuditEvent(
            owner_sub=owner_sub,
            entity_type="outreach_message",
            entity_id=str(message.id),
            action="send_attempt",
            status=message.status,
            details={
                "provider": result.provider,
                "provider_message_id": result.provider_message_id,
                "error": result.error_message,
            },
        )
    )
    await db.commit()
    return {
        "message_id": str(message.id),
        "status": message.status,
        "provider": result.provider,
        "provider_message_id": result.provider_message_id,
        "error": result.error_message,
    }
