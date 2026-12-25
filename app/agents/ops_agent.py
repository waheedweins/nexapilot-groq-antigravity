"""Operations Agent — executes real safe actions and defers risky ones to human approval.

Status semantics:
  - executed:               database write succeeded
  - sent:                   external provider accepted the notification
  - skipped:                safe action not executed because integration is unconfigured
  - failed:                 database or external provider call failed
  - pending_human_approval: action is not on the SAFE_ACTIONS allowlist
"""

import httpx

from app.agents.base import GraphState, log_step
from app.config import get_settings
from app.database import session as db_session
from app.database.models import AuditEvent, Lead
from app.logging_config import get_logger

name = "ops_agent"
logger = get_logger(__name__)

SAFE_ACTIONS = {"log_lead", "notify_slack_summary"}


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
    if not settings.slack_webhook_url:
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
            res = await client.post(settings.slack_webhook_url, json=message)
            res.raise_for_status()
        return (
            {"action": "notify_slack_summary", "status": "sent"},
            f"{name}: sent Slack summary for '{company}'",
        )
    except httpx.HTTPError as e:
        logger.exception("ops_slack_notify_failed", error=str(e))
        return (
            {"action": "notify_slack_summary", "status": "failed", "error": str(e)},
            f"{name}: failed to send Slack summary for '{company}'",
        )


async def run(state: GraphState) -> GraphState:
    payload = state.get("payload", {})
    requested_action = payload.get("action", "log_lead")

    if requested_action == "log_lead":
        result, message = await _handle_log_lead(state)
    elif requested_action == "notify_slack_summary":
        result, message = await _handle_notify_slack_summary(state)
    else:
        result = {"action": requested_action, "status": "pending_human_approval"}
        message = f"{name}: '{requested_action}' requires human approval, not executed"

    return {
        "ops_result": result,
        "log": log_step(state, message),
    }
