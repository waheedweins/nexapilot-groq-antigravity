from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.database.session import AsyncSessionLocal

router = APIRouter(tags=["health"])


@router.get("/health")
async def health_check() -> dict:
    """Liveness probe. No auth, no dependencies — must always respond fast."""
    return {"status": "healthy"}


@router.get("/health/ready")
async def readiness_check(request: Request) -> JSONResponse:
    """Readiness probe — verifies database reachability and Redis pool status."""
    try:
        async with AsyncSessionLocal() as session:
            await session.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        db_ok = False

    redis_ok: bool | None = None
    arq_pool = getattr(request.app.state, "arq_pool", None)
    if arq_pool is not None and hasattr(arq_pool, "ping"):
        try:
            await arq_pool.ping()
            redis_ok = True
        except Exception:
            redis_ok = False

    payload = {
        "status": "ready" if db_ok else "degraded",
        "database": db_ok,
        "redis": redis_ok,
    }
    http_status = status.HTTP_200_OK if db_ok else status.HTTP_503_SERVICE_UNAVAILABLE
    return JSONResponse(status_code=http_status, content=payload)
