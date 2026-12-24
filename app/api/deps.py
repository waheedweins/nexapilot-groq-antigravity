"""Shared FastAPI dependencies: Auth0 OIDC verification, API-key auth, and DB session."""

import hmac
import time

import httpx
from fastapi import Depends, Header, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt

from app.config import get_settings
from app.database.session import get_db  # noqa: F401 (re-exported for routers)
from app.logging_config import get_logger

logger = get_logger(__name__)

# HTTPBearer extracts the Authorization: Bearer <token> header automatically
security = HTTPBearer(auto_error=True)

JWKS_CACHE_TTL_SECONDS = 3600.0
JWKS_REQUEST_TIMEOUT_SECONDS = 10.0

_jwks_cache: dict[str, tuple[float, dict]] = {}


def clear_jwks_cache() -> None:
    """Clears the in-memory Auth0 JWKS cache (useful for tests or manual key rotation)."""
    _jwks_cache.clear()


async def _fetch_jwks(domain: str, force_refresh: bool = False) -> dict:
    """Fetches and TTL-caches Auth0's JWKS document for the given domain."""
    now = time.monotonic()
    cached = _jwks_cache.get(domain)
    if cached and not force_refresh:
        expires_at, jwks = cached
        if now < expires_at:
            return jwks

    jwks_url = f"https://{domain}/.well-known/jwks.json"
    try:
        async with httpx.AsyncClient(timeout=JWKS_REQUEST_TIMEOUT_SECONDS) as client:
            jwks_res = await client.get(jwks_url)
            jwks_res.raise_for_status()
            jwks = jwks_res.json()
    except (httpx.HTTPError, ValueError) as e:
        logger.error("auth0_jwks_fetch_failed", domain=domain, error=str(e))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication provider temporarily unavailable.",
        ) from e

    if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list):
        logger.error("auth0_jwks_invalid_format", domain=domain)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication provider returned invalid JWKS.",
        )

    _jwks_cache[domain] = (now + JWKS_CACHE_TTL_SECONDS, jwks)
    return jwks


def _extract_rsa_key(jwks: dict, kid: str | None) -> dict:
    if not kid:
        return {}
    for key in jwks.get("keys", []):
        if key.get("kid") == kid:
            return {
                "kty": key.get("kty"),
                "kid": key.get("kid"),
                "use": key.get("use"),
                "n": key.get("n"),
                "e": key.get("e"),
            }
    return {}


async def require_api_key(x_api_key: str = Header(default="")) -> None:
    """Legacy API-key authentication (retained for fallback or service-to-service calls)."""
    settings = get_settings()
    if not x_api_key or not hmac.compare_digest(x_api_key, settings.api_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid API key",
        )


async def verify_auth0_token(
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> dict:
    """Validates Auth0 RS256 JWT access tokens using a TTL-cached JWKS endpoint."""
    settings = get_settings()
    if not settings.auth0_domain or not settings.auth0_audience:
        logger.error("auth0_not_configured")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication is not configured.",
        )

    token = credentials.credentials

    try:
        unverified_header = jwt.get_unverified_header(token)
        kid = unverified_header.get("kid")

        jwks = await _fetch_jwks(settings.auth0_domain)
        rsa_key = _extract_rsa_key(jwks, kid)

        # Retry once with a forced refresh in case Auth0 rotated signing keys.
        if not rsa_key:
            jwks = await _fetch_jwks(settings.auth0_domain, force_refresh=True)
            rsa_key = _extract_rsa_key(jwks, kid)

        if not rsa_key:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unable to find appropriate JWKS key.",
            )

        payload = jwt.decode(
            token,
            rsa_key,
            algorithms=["RS256"],
            audience=settings.auth0_audience,
            issuer=f"https://{settings.auth0_domain}/",
        )
        return payload
    except JWTError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid token credentials: {str(e)}",
        ) from e
