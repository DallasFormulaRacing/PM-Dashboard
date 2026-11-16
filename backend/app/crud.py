from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import utcnow
from app.models import User


async def upsert_user(
    session: AsyncSession, discord_user_id, username, name, avatar_url, roles, guilds, is_admin
) -> User:
    """Insert the user, or refresh their Discord profile if this discord_user_id has logged in before.
    Commits, and returns the saved User (the caller needs user.id for the JWT)."""
    values = dict(
        discord_user_id=discord_user_id,
        discord_username=username,
        # users.name is NOT NULL (the dashboard shows it); fall back to the username if Discord has no display name.
        name=name or username,
        avatar_url=avatar_url,
        roles=roles,
        guilds=guilds,
        is_admin=is_admin,
        last_login_at=func.now(),
    )
    stmt = insert(User).values(**values)
    stmt = stmt.on_conflict_do_update(
        index_elements=[User.discord_user_id],
        set_={
            "discord_username": stmt.excluded.discord_username,
            "name": stmt.excluded.name,
            "avatar_url": stmt.excluded.avatar_url,
            "roles": stmt.excluded.roles,
            "guilds": stmt.excluded.guilds,
            "is_admin": stmt.excluded.is_admin,
            "last_login_at": func.now(),
            "updated_at": utcnow(),
        },
    ).returning(User)
    # populate_existing: if the user is already loaded in this session, overwrite it with the new values.
    result = await session.execute(stmt, execution_options={"populate_existing": True})
    user = result.scalar_one()
    await session.commit()
    return user
