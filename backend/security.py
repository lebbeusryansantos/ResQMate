import os
import secrets
from datetime import datetime, timedelta, timezone
import jwt
from dotenv import load_dotenv
from fastapi import Request, HTTPException, Depends
from sqlalchemy import text
from backend.database import engine

load_dotenv()

JWT_ALGORITHM = "HS256"
MIN_JWT_SECRET_BYTES = 32
_KNOWN_WEAK_SECRETS = {
    "supersecretkey",
    "secret",
    "secretkey",
    "changeme",
    "default",
    "password",
}


def get_jwt_secret() -> str:
    """Return the validated environment-provided JWT signing secret (>= 32 bytes)."""
    raw_secret = os.getenv("JWT_SECRET")
    if not raw_secret or not raw_secret.strip():
        raise RuntimeError(
            "JWT_SECRET environment variable is required and must not be empty."
        )

    secret = raw_secret.strip()
    if secret.lower() in _KNOWN_WEAK_SECRETS:
        raise RuntimeError(
            "JWT_SECRET must not use a known weak or placeholder value."
        )

    if len(secret.encode("utf-8")) < MIN_JWT_SECRET_BYTES:
        raise RuntimeError(
            f"JWT_SECRET must contain at least {MIN_JWT_SECRET_BYTES} bytes of secret material."
        )

    return secret


def validate_jwt_config() -> None:
    """Validate JWT configuration during application startup."""
    get_jwt_secret()


def create_access_token(
    user_id: int,
    role: str,
    expires_delta: timedelta = timedelta(hours=24),
) -> str:
    """Create a signed HS256 JWT with timezone-aware UTC expiration and unique jti."""
    exp_time = datetime.now(timezone.utc) + expires_delta
    payload = {
        "sub": str(user_id),
        "role": role,
        "jti": secrets.token_hex(16),
        "exp": exp_time,
    }
    return jwt.encode(payload, get_jwt_secret(), algorithm=JWT_ALGORITHM)


def get_session_token(request: Request):
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid token")
    return auth_header.split(" ")[1]


def get_current_user(token: str = Depends(get_session_token)):
    jwt_secret = get_jwt_secret()
    try:
        payload = jwt.decode(token, jwt_secret, algorithms=[JWT_ALGORITHM])
        sub = payload.get("sub")
        if sub is None:
            raise HTTPException(status_code=401, detail="Invalid token payload")
        try:
            token_user_id = int(sub)
        except (TypeError, ValueError):
            raise HTTPException(status_code=401, detail="Invalid token payload")
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Session expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")

    with engine.connect() as conn:
        result = conn.execute(
            text(
                "SELECT user_id, role, session_token FROM users "
                "WHERE user_id = :uid AND session_token = :token"
            ),
            {"uid": token_user_id, "token": token},
        ).fetchone()

        if not result:
            raise HTTPException(status_code=401, detail="Invalid session or logged out")

        return {"user_id": result.user_id, "role": result.role}

def require_role(allowed_roles: list[str]):
    def role_checker(user: dict = Depends(get_current_user)):
        if user["role"] not in allowed_roles:
            raise HTTPException(status_code=403, detail="Forbidden: insufficient permissions")
        return user
    return role_checker

def get_current_admin(user: dict = Depends(require_role(["admin"]))):
    return user

def get_current_staff(user: dict = Depends(require_role(["staff"]))):
    return user

def get_current_customer(user: dict = Depends(require_role(["community_user"]))):
    return user


def get_current_superadmin(user: dict = Depends(require_role(["superadmin"]))):
    return user
