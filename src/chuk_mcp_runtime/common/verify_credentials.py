# chuk_mcp_runtime/common/verify_credentials.py
"""
JWT-based credential validation for the CHUK MCP runtime.

* Reads secret, allowed algorithms, and leeway from env vars.
  - There is NO default signing secret: ``JWT_SECRET_KEY`` must be set, or
    every token is rejected and bearer-auth startup fails closed.
* Adds a small leeway so that fractional-second ``exp`` values created
  with ``datetime.utcnow().timestamp()`` don't fail validation by a
  couple of milliseconds.
"""

from __future__ import annotations

import os
from typing import List, Optional

import jwt
from jwt import PyJWTError
from jwt.exceptions import ExpiredSignatureError
from starlette.exceptions import HTTPException
from starlette.status import HTTP_401_UNAUTHORIZED

# ---------------------------------------------------------------------------#
# Configuration (overridable via env vars)
# ---------------------------------------------------------------------------#
JWT_SECRET_KEY: Optional[str] = os.getenv("JWT_SECRET_KEY") or None

# Placeholder values that are never accepted as a signing secret.
_INSECURE_DEFAULT_SECRETS = frozenset({"my-test-key"})
MIN_SECRET_BYTES = 32
JWT_ALGORITHM: str = os.getenv("JWT_ALGORITHM", "HS256")

# Allowed algs - comma-separated env var or sensible default set
_default_algs = f"{JWT_ALGORITHM},HS384,HS512"
JWT_ALLOWED_ALGORITHMS: List[str] = [
    alg.strip()
    for alg in os.getenv("JWT_ALLOWED_ALGORITHMS", _default_algs).split(",")
    if alg.strip()
]

# Leeway in *seconds* to tolerate clock drift / sub-second rounding
JWT_LEEWAY: int = int(os.getenv("JWT_LEEWAY", "1"))


# ---------------------------------------------------------------------------#
# Public API
# ---------------------------------------------------------------------------#
def check_jwt_secret(secret: Optional[str] = None, *, enforce_length: bool = True) -> str:
    """
    Return the signing secret or raise ``RuntimeError`` if it is unusable.

    Unusable means: unset/empty, a known placeholder value, or (when
    *enforce_length*) shorter than ``MIN_SECRET_BYTES``.
    """
    key = JWT_SECRET_KEY if secret is None else secret
    if not key:
        raise RuntimeError("JWT_SECRET_KEY must be set when server.auth is 'bearer'")
    if key in _INSECURE_DEFAULT_SECRETS:
        raise RuntimeError("JWT_SECRET_KEY is set to a placeholder value; use a different secret")
    if enforce_length and len(key.encode()) < MIN_SECRET_BYTES:
        raise RuntimeError(f"JWT_SECRET_KEY must be at least {MIN_SECRET_BYTES} bytes long")
    return key


async def validate_token(token: str) -> dict:
    """
    Decode **token** and return its claims dict on success.

    Raises
    ------
    starlette.exceptions.HTTPException
        401 Unauthorized with details “Token has expired” or “Invalid token”.
    """
    try:
        key = check_jwt_secret(enforce_length=False)
    except RuntimeError:
        # Misconfigured server: fail closed, never verify against a weak key.
        raise HTTPException(
            status_code=HTTP_401_UNAUTHORIZED,
            detail="Invalid token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None

    try:
        payload = jwt.decode(
            token,
            key,
            algorithms=JWT_ALLOWED_ALGORITHMS,
            leeway=JWT_LEEWAY,
        )
        # Echo the raw token back so middleware can forward it if needed
        payload["token"] = token
        return payload

    except ExpiredSignatureError:
        # Specific expired-token case
        raise HTTPException(
            status_code=HTTP_401_UNAUTHORIZED,
            detail="Token has expired",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None

    except PyJWTError:
        # Any other JWT error → generic invalid-token response
        raise HTTPException(
            status_code=HTTP_401_UNAUTHORIZED,
            detail="Invalid token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None
