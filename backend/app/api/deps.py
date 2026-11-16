"""FastAPI dependencies, the equivalent of Spring's filters/argument resolvers: each endpoint lists
what it needs in its signature and FastAPI builds it per request.

    session  <- get_session            (one AsyncSession per request, shared by everything below)
    user     <- get_current_user       (reads the Bearer token, loads the User; 401 if anything is wrong)
    admin    <- require_admin          (get_current_user, then 403 unless user.is_admin)
"""

import uuid
from collections.abc import AsyncIterator

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_async_session_factory
from app.models import User
from app.security import decode_access_token

# auto_error=False: a missing header comes back to us as None so we can answer 401 ourselves.
bearer_scheme = HTTPBearer(auto_error=False)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with get_async_session_factory()() as session:
        yield session  # leaving the block closes the session; anything uncommitted is rolled back


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    session: AsyncSession = Depends(get_session),
) -> User:
    unauthorized = HTTPException(
        status.HTTP_401_UNAUTHORIZED, "Not authenticated", headers={"WWW-Authenticate": "Bearer"}
    )
    if credentials is None:
        raise unauthorized
    try:
        payload = decode_access_token(credentials.credentials)
        user_id = uuid.UUID(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError, TypeError, AttributeError):
        raise unauthorized from None
    user = await session.get(User, user_id)
    if user is None:
        raise unauthorized
    return user


async def require_admin(user: User = Depends(get_current_user)) -> User:
    # Checked against the database, not the token's is_admin claim, so demoting someone takes effect at once.
    if not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admin only")
    return user
