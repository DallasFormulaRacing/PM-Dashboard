import secrets
from urllib.parse import urlencode
import httpx 


from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import RedirectResponse

from config import settings

router = APIRouter(prefix="/auth")

valid_states = set()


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
async def callback(code: str = Query(...), state: str | None = Query(default=None)):
    if not state or state not in valid_states:
        raise HTTPException(status_code=400, detail="Invalid or missing Oauth State")
    valid_states.discard(state)

    payload = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": settings.DFR_REDIRECT_URI,
        "client_id": settings.DFR_CLIENT_ID,
        "client_secret": settings.DFR_CLIENT_SECRET,
    }
    async with httpx.AsyncClient() as client:
        token_res = await client.post(settings.DFR_TOKEN_URL, data=payload)
        if token_res.status_code != 200:
            raise HTTPException(
                status_code=token_res.status_code,
                detail=f"Token exchange failed: {token_res.text}"
            )
        token_data = token_res.json()

        access_token = token_data.get("access_token")
        headers =  {"Authorization": f"Bearer {access_token}"} if access_token else {}
        userinfo_res = await client.get(settings.DFR_USERINFO_URL, headers=headers)
        userinfo = userinfo_res.json() if userinfo_res.status_code == 200 else {}

        return {
            "token_keys": list(token_data.keys()),
            "userinfo": userinfo,
        }