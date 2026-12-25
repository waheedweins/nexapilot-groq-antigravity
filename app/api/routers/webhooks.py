"""Inbound webhook router secured with HMAC-SHA256 signatures and replay protection."""

import hashlib
import hmac
import json
import time

from fastapi import APIRouter, Header, HTTPException, Request, status

from app.config import get_settings
from app.logging_config import get_logger

router = APIRouter(prefix="/v1/webhooks", tags=["webhooks"])
logger = get_logger(__name__)


def compute_webhook_signature(secret: str, timestamp: str, raw_body: bytes) -> str:
    """Computes hex HMAC-SHA256 signature over '<timestamp>.<raw_body>'."""
    signed_payload = f"{timestamp}.".encode() + raw_body
    return hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()


@router.post("/n8n")
async def n8n_webhook(
    request: Request,
    x_webhook_signature: str = Header(default=""),
    x_webhook_timestamp: str = Header(default=""),
) -> dict:
    """Inbound webhook for n8n workflows verified by HMAC-SHA256 + timestamp replay window."""
    settings = get_settings()
    if not x_webhook_signature or not x_webhook_timestamp:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing webhook signature or timestamp",
        )

    try:
        ts = int(x_webhook_timestamp)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook timestamp",
        ) from e

    if abs(int(time.time()) - ts) > settings.webhook_max_skew_seconds:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Webhook timestamp outside allowed replay window",
        )

    raw_body = await request.body()
    expected = compute_webhook_signature(
        settings.n8n_webhook_secret, x_webhook_timestamp, raw_body
    )
    provided = x_webhook_signature.removeprefix("sha256=").strip().lower()
    if not hmac.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid signature"
        )

    try:
        body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON payload"
        ) from e

    if not isinstance(body, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="JSON body must be an object"
        )

    logger.info("n8n_webhook_received", keys=list(body.keys()))
    return {"status": "received", "event": body.get("event")}
