"""app/api/routers/agents.py — Asynchronous Agent Orchestration Router via ARQ & Redis"""

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, verify_auth0_token
from app.core.cache import get_cached_response
from app.core.guardrails import validate_input_guardrail
from app.core.lead_intent import classify_lead_intent
from app.core.output_guardrails import walk_and_sanitize
from app.logging_config import get_logger
from app.memory import session_store

router = APIRouter(prefix="/v1/agents", tags=["agents"], dependencies=[Depends(verify_auth0_token)])
logger = get_logger(__name__)

TaskType = Literal["research_only", "lead_qualification", "operations"]


class InvokeRequest(BaseModel):
    task_type: TaskType = Field(
        default="lead_qualification",
        description="research_only | lead_qualification | operations",
    )
    session_id: str | None = None
    payload: dict = Field(default_factory=dict)


class EnqueueResponse(BaseModel):
    status: str
    job_id: str
    session_id: str
    message: str


@router.post("/invoke", response_model=EnqueueResponse)
async def invoke_agent(
    request: Request,
    body: InvokeRequest,
    db: AsyncSession = Depends(get_db),
    token_payload: dict = Depends(verify_auth0_token),
) -> EnqueueResponse:
    """Enqueues a multi-agent workflow into the Redis ARQ worker queue."""
    owner_sub = str(token_payload.get("sub", "")) or None

    # 1. Validate payload against prompt injection and structural guardrails
    await validate_input_guardrail(body.payload)

    # 2. Classify lead intent (live research vs cached operations)
    execution_intent = await classify_lead_intent(body.task_type, body.payload)

    # 3. Return cached result directly when available for cached operations
    if execution_intent == "cached_operations":
        cached_data = await get_cached_response(db, body.task_type, body.payload)
        if cached_data:
            logger.info("returning_cached_lead_response", task_type=body.task_type)
            cached_session = await session_store.create_session(
                db,
                task_type=body.task_type,
                initial_state=cached_data,
                owner_sub=owner_sub,
            )
            await session_store.update_session_state(
                db, cached_session, state=cached_data, status="completed"
            )
            return EnqueueResponse(
                status="cache_hit",
                job_id="cached",
                session_id=str(cached_session.id),
                message="Returned cached workflow result.",
            )

    # 4. Get ARQ Redis Pool before creating a running session
    arq_pool = getattr(request.app.state, "arq_pool", None)
    if not arq_pool:
        raise HTTPException(
            status_code=503, detail="Redis ARQ worker pool is not initialized."
        )

    # 5. Create initial session record scoped to the authenticated owner
    session = await session_store.create_session(
        db,
        task_type=body.task_type,
        initial_state=body.payload,
        owner_sub=owner_sub,
    )
    session_id = str(session.id)

    # 6. Push job to Redis; mark session failed if enqueue fails so it never stays stuck
    try:
        job = await arq_pool.enqueue_job(
            "execute_agent_workflow_task",
            session_id=session_id,
            task_type=body.task_type,
            payload=body.payload,
            owner_sub=owner_sub,
        )
    except Exception as e:
        logger.exception("agent_workflow_enqueue_failed", session_id=session_id, error=str(e))
        await session_store.update_session_state(
            db, session, state={"error": f"Queue dispatch failed: {e}"}, status="failed"
        )
        raise HTTPException(
            status_code=503, detail="Failed to enqueue workflow job."
        ) from e

    logger.info("agent_workflow_enqueued_to_redis", session_id=session_id, job_id=job.job_id)

    return EnqueueResponse(
        status="enqueued",
        job_id=job.job_id,
        session_id=session_id,
        message="Workflow successfully enqueued to Redis background workers.",
    )


@router.get("/sessions/{session_id}")
async def get_session(
    session_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    token_payload: dict = Depends(verify_auth0_token),
) -> dict:
    owner_sub = str(token_payload.get("sub", "")) or None
    session = await session_store.get_session(db, session_id, owner_sub=owner_sub)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found.")

    # Sanitize session state before returning
    safe_state = walk_and_sanitize(session.state)

    return {
        "id": str(session.id),
        "task_type": session.task_type,
        "status": session.status,
        "state": safe_state,
    }
