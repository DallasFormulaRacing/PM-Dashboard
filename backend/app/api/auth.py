import logging
import secrets
from urllib.parse import urldefrag, urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app import crud
from app.api.deps import get_session
from app.config import get_settings
from app.roles import is_admin_from_roles
from app.security import create_access_token

log = logging.getLogger(__name__)

settings = get_settings()

router = APIRouter(prefix="/auth")

# Pending login states. In-memory on purpose (fine for now): it is emptied on every restart and each
# server process has its own copy, so with more than one worker a callback can land on a process that
# never saw the state and get a 400. Move to Redis (SET with an expiry) before running several workers.
valid_states = set()

HTTP_TIMEOUT_SECONDS = 10.0


@router.get("/login")
def login():
    state = secrets.token_urlsafe(32)
    valid_states.add(state)

    params = {
        "client_id": settings.DFR_CLIENT_ID,
        "redirect_uri": settings.DFR_REDIRECT_URI,
        "response_type": "code",
        "scope": "openid profile roles",
        "state": state,
    }
    return RedirectResponse(f"{settings.DFR_AUTH_URL}?{urlencode(params)}")


@router.get("/callback")
async def callback(
    code: str | None = None,
    state: str | None = None,
    session: AsyncSession = Depends(get_session),
):
    # 1. State check. Removing it makes it single-use, even if the rest of this request fails.
    if not state or state not in valid_states:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid or expired login state")
    valid_states.discard(state)
    if not code:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Missing authorization code")

    # 2 + 3. Trade the code for a token, then ask DFR who the token belongs to.
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as http:
        access_token = await _exchange_code(http, code)
        info = await _fetch_userinfo(http, access_token)

    discord_user_id = info.get("discord_id") or info.get("sub")
    if not discord_user_id:
        log.warning("DFR userinfo had no discord_id/sub claim")
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Login service returned an unexpected response")

    # 4. Save the user. Role *names* are what is_admin_from_roles and users.roles expect (see _role_names).
    roles = _role_names(info.get("roles"))
    user = await crud.upsert_user(
        session,
        discord_user_id=str(discord_user_id),
        username=info.get("discord_username"),
        name=info.get("discord_name"),
        avatar_url=info.get("avatar_url"),
        roles=roles,
        guilds=info.get("guilds"),  # DFR does not send guilds today, so this is normally None
        is_admin=is_admin_from_roles(roles),
    )

    # 5. Our own token (not DFR's) for talking to this API.
    token = create_access_token(str(user.id), user.is_admin)

    # 6. Hand the browser over to the frontend. The target comes ONLY from settings (never from the request, so
    # this cannot be turned into an open redirect). The token goes in the URL fragment: browsers never send the
    # fragment to a server, so it stays out of access logs and Referer headers (a query string would not).
    frontend_url = settings.FRONTEND_LOGIN_REDIRECT_URL.strip()
    if not frontend_url:
        log.error("FRONTEND_LOGIN_REDIRECT_URL is not set; cannot finish login")
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Frontend login redirect URL is not configured")
    fragment = urlencode({"access_token": token, "token_type": "bearer"})
    return RedirectResponse(
        f"{urldefrag(frontend_url).url}#{fragment}",  # urldefrag: drop any fragment already in the setting
        status_code=status.HTTP_302_FOUND,
        headers={"Cache-Control": "no-store"},  # the Location header holds a token: don't let anything cache it
    )


async def _exchange_code(http: httpx.AsyncClient, code: str) -> str:
    """POST the code to DFR. DFR reads form data (request.form) and accepts the client id/secret in the
    form body (client_secret_post) or an HTTP Basic header. redirect_uri must equal the one sent to /authorize."""
    try:
        response = await http.post(
            settings.DFR_TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": settings.DFR_REDIRECT_URI,
                "client_id": settings.DFR_CLIENT_ID,
                "client_secret": settings.DFR_CLIENT_SECRET.get_secret_value(),
            },
        )
        response.raise_for_status()
        return response.json()["access_token"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        # Log only the kind of failure and the status: never the request body, URL or response text.
        log.warning("DFR token exchange failed: %s", _describe(exc))
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Login service did not accept the sign-in") from None


async def _fetch_userinfo(http: httpx.AsyncClient, access_token: str) -> dict:
    try:
        response = await http.get(settings.DFR_USERINFO_URL, headers={"Authorization": f"Bearer {access_token}"})
        response.raise_for_status()
        info = response.json()
        if not isinstance(info, dict):
            raise TypeError("userinfo is not a JSON object")
        return info
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        log.warning("DFR userinfo request failed: %s", _describe(exc))
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Could not load your profile from the login service") from None


def _role_names(raw) -> list[str]:
    """DFR's /userinfo sends roles as an object {role_id: role_name}. Iterating that dict directly would
    give the IDs, so take .values(). A list (not what DFR sends today) is taken as already being names."""
    if isinstance(raw, dict):
        return [str(name) for name in raw.values()]
    if isinstance(raw, list):
        return [str(name) for name in raw]
    return []


def _describe(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__
