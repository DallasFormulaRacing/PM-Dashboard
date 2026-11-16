from datetime import datetime, timedelta, timezone

import jwt

from app.config import get_settings

ALGORITHM = "HS256"
EXPIRE_HOURS = 3


def _secret() -> str:
    secret = get_settings().jwt_secret.get_secret_value()
    if not secret:
        # Config defaults to empty so the worker doesn't need it; never sign or verify with an empty key.
        raise RuntimeError("JWT_SECRET is not set")
    return secret


def create_access_token(user_id: str, is_admin: bool) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_id,
        "is_admin": is_admin,
        "iat": now,
        "exp": now + timedelta(hours=EXPIRE_HOURS),
    }
    return jwt.encode(payload, _secret(), algorithm=ALGORITHM)


def decode_access_token(token: str) -> dict:
    return jwt.decode(token, _secret(), algorithms=[ALGORITHM])
