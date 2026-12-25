"""app/workers/arq_worker.py — ARQ Redis Background Worker Definition"""

import uuid

from arq.connections import RedisSettings
from sqlalchemy import select

from app.config import get_settings
from app.core.cache import set_cached_response
from app.database.models import Campaign, ICPProfile
from app.database.session import AsyncSessionLocal
from app.graph.orchestrator import run_orchestrator
from app.logging_config import get_logger
from app.memory import session_store
from app.services.prospect_discovery import discover_and_store_prospects

logger = get_logger(__name__)
settings = get_settings()


async def execute_agent_workflow_task(
    ctx: dict,
    session_id: str,
    task_type: str,
    payload: dict,
    owner_sub: str | None = None,
) -> dict:
    """ARQ worker task that executes the multi-agent workflow asynchronously."""
    logger.info("arq_task_started", session_id=session_id, task_type=task_type)
    session_uuid = uuid.UUID(session_id)

    try:
        initial_state = {
            "session_id": session_id,
            "owner_sub": owner_sub,
            "task_type": task_type,
            "payload": payload,
            "log": [],
        }

        final_state = await run_orchestrator(initial_state)
        state_dict = dict(final_state)

        async with AsyncSessionLocal() as db:
            session = await session_store.get_session(db, session_uuid)
            if session:
                await session_store.update_session_state(
                    db, session, state=state_dict, status="completed"
                )
            await set_cached_response(db, task_type, payload, state_dict)

        logger.info("arq_task_completed", session_id=session_id)
        return {"status": "success", "session_id": session_id}

    except Exception as e:
        logger.exception("arq_task_failed", session_id=session_id, error=str(e))
        try:
            async with AsyncSessionLocal() as db:
                session = await session_store.get_session(db, session_uuid)
                if session:
                    await session_store.update_session_state(
                        db, session, state={"error": str(e)}, status="failed"
                    )
        except Exception as db_err:
            logger.error(
                "arq_task_failure_persist_failed",
                session_id=session_id,
                error=str(db_err),
            )
        raise


async def run_campaign_discovery_task(
    ctx: dict,
    campaign_id: str,
    owner_sub: str,
) -> dict:
    """ARQ worker task that runs prospect discovery and scoring for a campaign."""
    campaign_uuid = uuid.UUID(campaign_id)
    async with AsyncSessionLocal() as db:
        campaign = (
            await db.execute(
                select(Campaign).where(
                    Campaign.id == campaign_uuid,
                    Campaign.owner_sub == owner_sub,
                )
            )
        ).scalar_one_or_none()
        if campaign is None:
            return {"status": "not_found", "campaign_id": campaign_id}
        icp = (
            await db.execute(
                select(ICPProfile).where(ICPProfile.campaign_id == campaign.id)
            )
        ).scalar_one_or_none()
        return await discover_and_store_prospects(db, campaign, icp=icp)


class WorkerSettings:
    """ARQ Worker configuration settings."""

    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    functions = [execute_agent_workflow_task, run_campaign_discovery_task]
    max_jobs = 10
    job_timeout = 300  # 5 minutes max per agent run
    max_tries = 3
