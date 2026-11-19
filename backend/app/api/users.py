import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_admin
from app.api.schemas import DiscordLink, UserOut
from app.db import get_db
from app.models import User

router = APIRouter(prefix="/users", tags=["users"])


@router.put("/{user_id}/discord", response_model=UserOut)
async def link_discord(
    user_id: uuid.UUID,
    body: DiscordLink,
    admin: User = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> User:
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")

    if user.discord_user_id != body.discord_user_id:
        user.discord_user_id = body.discord_user_id
        # The cached DM channel belongs to the old Discord account; the worker opens a new one on next send.
        user.discord_dm_channel_id = None
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise HTTPException(status.HTTP_409_CONFLICT, "That Discord ID is already linked to another user") from None
    return user
