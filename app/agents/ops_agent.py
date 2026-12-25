"""Operations Agent — executes real safe actions and defers risky ones to human approval.

Status semantics:
- executed:               database write succeeded
- sent:                   external provider accepted the notification
- skipped:                safe action not executed because integration is unconfigured
- failed:                 database or external provider call failed
- pending_human_approval: action is not on the SAFE_ACTIONS allowlist (or not approved)
"""

import base64
from email.message import EmailMessage

import httpx

from app.agents.base import GraphState, log_step
from app.config import get_settings
from app.database import session as db_session
from app.database.models import AuditEvent, Lead
from app.logging_config import get_logger

name = "ops_agent"
logger = get_logger(__name__)

SAFE_ACTIONS = {"log_lead", "notify_slack_summary"}
APPROVAL_REQUIRED_ACTIONS = {"send_gmail_summary", "send_whatsapp_summary"}


def _format_lead_summary(state: GraphState) -> tuple[str, str]:
    payload = state.get("payload", {})
    company = str(payload.get("company_name") or payload.get("website") or "Unknown")
    score = state.get("lead_score") or "unscored"
    points = state.get("lead_score_points")
    score_text = f"{score} ({points}/100)" if points is not None else str(score)
    reasoning = (state.get("lead_reasoning") or "").strip()
    body = (
        f"NexaPilot Lead Summary\n"
        f"Company: {company}\n"
        f"Score: {score_text}\n"
        f"Website: {payload.get('website') or 'N/A'}\n"
        f"Contact Email: {payload.get('contact_email') or 'N/A'}\n"
    )
    if reasoning:
        body += f"Reasoning: {reasoning}\n"
    return company, body


async def _record_audit_event(
    state: GraphState,
    action: str,
    status: str,
    details: dict,
    entity_type: str = "lead",
    entity_id: str | None = None,
) -> None:
    try:
        async with db_session.AsyncSessionLocal() as db:
            db.add(
                AuditEvent(
                    owner_sub=state.get("owner_sub"),
                    entity_type=entity_type,
                    entity_id=entity_id or str(state.get("lead_id") or "n/a"),
                    action=action,
                    status=status,
                    details=details,
                )
            )
            await db.commit()
    except Exception as e:
        logger.exception("ops_audit_log_failed", action=action, error=str(e))


async def _handle_log_lead(state: GraphState) -> tuple[dict, str]:
    payload = state.get("payload", {})
    company_name = str(
        payload.get("company_name") or payload.get("website") or "Unknown Company"
    )
    owner_sub = state.get("owner_sub")
    enrichment = {
        "research_notes": state.get("research_notes", []),
        "score_points": state.get("lead_score_points"),
        "score_breakdown": state.get("lead_score_breakdown"),
    }

    try:
        async with db_session.AsyncSessionLocal() as db:
            lead = Lead(
                owner_sub=owner_sub,
                company_name=company_name,
                website=payload.get("website"),
                contact_email=payload.get("contact_email"),
                source=payload.get("source", "orchestrator"),
                score=state.get("lead_score"),
                reasoning=state.get("lead_reasoning"),
                enrichment=enrichment,
            )
            db.add(lead)
            await db.flush()
            db.add(
                AuditEvent(
                    owner_sub=owner_sub,
                    entity_type="lead",
                    entity_id=str(lead.id),
                    action="log_lead",
                    status="executed",
                    details={"company_name": company_name, "score": lead.score},
                )
            )
            await db.commit()
            lead_id = str(lead.id)

        result = {"action": "log_lead", "status": "executed", "lead_id": lead_id}
        return result, f"{name}: persisted lead '{company_name}' ({lead_id})"
    except Exception as e:
        logger.exception("ops_log_lead_failed", error=str(e))
        return (
            {"action": "log_lead", "status": "failed", "error": str(e)},
            f"{name}: failed to persist lead '{company_name}'",
        )


async def _handle_notify_slack_summary(state: GraphState) -> tuple[dict, str]:
    settings = get_settings()
    webhook_url = getattr(settings, "slack_webhook_url", None)
    if not webhook_url:
        return (
            {
                "action": "notify_slack_summary",
                "status": "skipped",
                "reason": "SLACK_WEBHOOK_URL is not configured",
            },
            f"{name}: skipped Slack notification (webhook URL not configured)",
        )

    payload = state.get("payload", {})
    company = payload.get("company_name") or payload.get("website") or "Unknown"
    score = state.get("lead_score") or "unscored"
    points = state.get("lead_score_points")
    score_text = f"{score} ({points}/100)" if points is not None else score
    message = {
        "text": f"NexaPilot Lead Summary — *{company}* | Score: `{score_text}`",
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            res = await client.post(webhook_url, json=message)
            res.raise_for_status()
        await _record_audit_event(
            state,
            action="notify_slack_summary",
            status="sent",
            details={"company_name": company},
        )
        return (
            {"action": "notify_slack_summary", "status": "sent"},
            f"{name}: sent Slack summary for '{company}'",
        )
    except httpx.HTTPError as e:
        logger.exception("ops_slack_notify_failed", error=str(e))
        await _record_audit_event(
            state,
            action="notify_slack_summary",
            status="failed",
            details={"company_name": company, "error": str(e)},
        )
        return (
            {"action": "notify_slack_summary", "status": "failed", "error": str(e)},
            f"{name}: failed to send Slack summary for '{company}'",
        )


async def _handle_send_gmail_summary(state: GraphState) -> tuple[dict, str]:
    settings = get_settings()
    access_token = getattr(settings, "gmail_access_token", None)
    payload = state.get("payload", {})
    recipient = payload.get("recipient_email") or payload.get("contact_email") or getattr(
        settings, "gmail_default_recipient", None
    )

    if not access_token or not recipient:
        reason = (
            "GMAIL_ACCESS_TOKEN is not configured"
            if not access_token
            else "recipient email is missing"
        )
        return (
            {"action": "send_gmail_summary", "status": "skipped", "reason": reason},
            f"{name}: skipped Gmail notification ({reason})",
        )

    company, body = _format_lead_summary(state)
    msg = EmailMessage()
    msg["To"] = recipient
    sender = getattr(settings, "gmail_sender_email", None)
    if sender:
        msg["From"] = sender
    msg["Subject"] = f"NexaPilot Lead Summary — {company}"
    msg.set_content(body)

    raw_message = base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")
    url = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            res = await client.post(
                url,
                headers={"Authorization": f"Bearer {access_token}"},
                json={"raw": raw_message},
            )
            res.raise_for_status()
            data = res.json() if res.content else {}

        message_id = data.get("id")
        await _record_audit_event(
            state,
            action="send_gmail_summary",
            status="sent",
            details={"recipient": recipient, "message_id": message_id, "company": company},
        )
        return (
            {
                "action": "send_gmail_summary",
                "status": "sent",
                "recipient": recipient,
                "message_id": message_id,
            },
            f"{name}: sent Gmail summary for '{company}' to {recipient}",
        )
    except httpx.HTTPError as e:
        logger.exception("ops_gmail_notify_failed", error=str(e))
        await _record_audit_event(
            state,
            action="send_gmail_summary",
            status="failed",
            details={"recipient": recipient, "company": company, "error": str(e)},
        )
        return (
            {"action": "send_gmail_summary", "status": "failed", "error": str(e)},
            f"{name}: failed to send Gmail summary for '{company}'",
        )


async def _handle_send_whatsapp_summary(state: GraphState) -> tuple[dict, str]:
    settings = get_settings()
    token = getattr(settings, "whatsapp_access_token", None)
    phone_number_id = getattr(settings, "whatsapp_phone_number_id", None)
    payload = state.get("payload", {})
    to_phone = payload.get("recipient_phone") or payload.get("contact_phone") or getattr(
        settings, "whatsapp_default_recipient", None
    )

    if not token or not phone_number_id or not to_phone:
        return (
            {
                "action": "send_whatsapp_summary",
                "status": "skipped",
                "reason": "WhatsApp Cloud API token, phone_number_id, or recipient is missing",
            },
            f"{name}: skipped WhatsApp notification (configuration or recipient missing)",
        )

    company, body = _format_lead_summary(state)
    url = f"https://graph.facebook.com/v21.0/{phone_number_id}/messages"
    template_name = getattr(settings, "whatsapp_template_name", None)

    if template_name:
        whatsapp_payload = {
            "messaging_product": "whatsapp",
            "to": str(to_phone),
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": getattr(settings, "whatsapp_template_lang", "en_US")},
                "components": [
                    {
                        "type": "body",
                        "parameters": [{"type": "text", "text": company}],
                    }
                ],
            },
        }
    else:
        # Note: free-form text only succeeds inside an active 24-hour customer service window.
        whatsapp_payload = {
            "messaging_product": "whatsapp",
            "to": str(to_phone),
            "type": "text",
            "text": {"preview_url": False, "body": body[:4096]},
        }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            res = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                json=whatsapp_payload,
            )
            res.raise_for_status()
            data = res.json() if res.content else {}

        wa_msg_id = (
            data.get("messages", [{}])[0].get("id")
            if isinstance(data.get("messages"), list)
            else None
        )
        await _record_audit_event(
            state,
            action="send_whatsapp_summary",
            status="sent",
            details={"recipient": to_phone, "message_id": wa_msg_id, "company": company},
        )
        return (
            {
                "action": "send_whatsapp_summary",
                "status": "sent",
                "recipient": to_phone,
                "message_id": wa_msg_id,
            },
            f"{name}: sent WhatsApp summary for '{company}' to {to_phone}",
        )
    except httpx.HTTPError as e:
        logger.exception("ops_whatsapp_notify_failed", error=str(e))
        await _record_audit_event(
            state,
            action="send_whatsapp_summary",
            status="failed",
            details={"recipient": to_phone, "company": company, "error": str(e)},
        )
        return (
            {"action": "send_whatsapp_summary", "status": "failed", "error": str(e)},
            f"{name}: failed to send WhatsApp summary for '{company}'",
        )


async def run(state: GraphState) -> GraphState:
    payload = state.get("payload", {})
    requested_action = payload.get("action", "log_lead")
    human_approved = bool(payload.get("human_approved") or state.get("human_approved"))

    if requested_action == "log_lead":
        result, message = await _handle_log_lead(state)
    elif requested_action == "notify_slack_summary":
        result, message = await _handle_notify_slack_summary(state)
    elif requested_action in APPROVAL_REQUIRED_ACTIONS and not human_approved:
        result = {
            "action": requested_action,
            "status": "pending_human_approval",
            "reason": "Outbound Gmail/WhatsApp requires explicit human approval",
        }
        message = f"{name}: '{requested_action}' requires human approval, not executed"
    elif requested_action == "send_gmail_summary":
        result, message = await _handle_send_gmail_summary(state)
    elif requested_action == "send_whatsapp_summary":
        result, message = await _handle_send_whatsapp_summary(state)
    else:
        result = {"action": requested_action, "status": "pending_human_approval"}
        message = f"{name}: '{requested_action}' requires human approval, not executed"

    return {
        "ops_result": result,
        "log": log_step(state, message),
    }
