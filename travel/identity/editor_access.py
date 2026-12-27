from functools import lru_cache

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt.exceptions import PyJWKClientConnectionError

from travel.core.settings import settings

bearer = HTTPBearer(auto_error=False, description="OAuth access token issued for Travel Wise")


@lru_cache
def key_client(url: str):
    return jwt.PyJWKClient(url, timeout=4)


def catalog_writer(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
    if not credentials:
        raise HTTPException(401, "Access token required", headers={"WWW-Authenticate": "Bearer"})
    if not settings.oidc_jwks_url:
        raise HTTPException(503, "Identity provider not configured")
    try:
        token = credentials.credentials
        key = key_client(str(settings.oidc_jwks_url)).get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            key.key,
            algorithms=["RS256"],
            issuer=settings.oidc_issuer,
            audience=settings.oidc_audience,
            options={"require": ["exp", "sub"]},
        )
    except PyJWKClientConnectionError:
        raise HTTPException(503, "Identity provider unavailable") from None
    except jwt.PyJWTError:
        raise HTTPException(
            401, "Invalid access token", headers={"WWW-Authenticate": "Bearer"}
        ) from None
    scope = claims.get("scope", "")
    if not isinstance(scope, str) or "catalog:write" not in scope.split():
        raise HTTPException(403, "catalog:write scope required")
