from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_admin
from app.api.schemas import AnnouncementCreate, AnnouncementOut
from app.db import get_db
from app.messaging import async_service
from app.messaging.payloads import PayloadTooLarge
from app.models import Announcement, User

router = APIRouter(prefix="/announcements", tags=["announcements"])


@router.post("", response_model=AnnouncementOut, status_code=status.HTTP_201_CREATED)
async def create_announcement(
    body: AnnouncementCreate,
    admin: User = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> Announcement:
    try:
        announcement = await async_service.post_announcement(
            session,
            author=admin,
            title=body.title,
            body=body.body,
            channel_purpose=body.channel_purpose,
            scheduled_for=body.scheduled_for,
        )
    except PayloadTooLarge as exc:
        await session.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from None
    await session.commit()
    return announcement
