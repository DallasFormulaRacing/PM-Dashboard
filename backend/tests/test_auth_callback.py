"""Tests for GET /auth/callback. No network (respx answers every httpx call and refuses unmocked ones), no
database (crud.upsert_user is replaced by a recording fake, the session dependency by a dummy), and fake
settings values set inside the fixture. The real crud.upsert_user uses Postgres-only SQL, so it is not run here."""

import logging
import uuid
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.api import auth
from app.api.deps import get_session
from app.config import get_settings

TOKEN_URL = "https://dfr.test/oauth/token"
USERINFO_URL = "https://dfr.test/userinfo"
CLIENT_SECRET = "test-client-secret-xyz"
JWT_SECRET = "test-jwt-secret-test-jwt-secret-123456"
FRONTEND_URL = "https://app.test/login/complete"  # fake FRONTEND_LOGIN_REDIRECT_URL
USER_ID = uuid.UUID("11111111-2222-3333-4444-555555555555")

DFR_USERINFO = {
    "sub": "9001",
    "discord_id": "9001",
    "discord_username": "ada_l",
    "discord_name": "Ada Lovelace",
    "avatar_hash": "abc",
    "avatar_url": "https://cdn.discordapp.com/avatars/9001/abc.png",
    "roles": {"111": "PM", "222": "Aero"},  # real DFR shape: {role_id: role_name}
    "subteams": ["Aero"],
}


class Env:
    """Everything a test needs: the HTTP client, the mocked DFR, and what upsert_user was called with."""

    def __init__(self, client, dfr, upserts):
        self.client, self.dfr, self.upserts = client, dfr, upserts

    def new_state(self) -> str:
        self.client.get("/auth/login", follow_redirects=False)
        return next(iter(auth.valid_states))

    def callback(self, state="s1", code="the-code", extra=None):
        params = {k: v for k, v in {"state": state, "code": code}.items() if v is not None}
        params.update(extra or {})
        # Never follow the redirect: there is no frontend here, and we want to inspect the 302 itself.
        return self.client.get("/auth/callback", params=params, follow_redirects=False)


@pytest.fixture
def env(monkeypatch):
    for name, value in {
        "DFR_AUTH_URL": "https://dfr.test/oauth/authorize",
        "DFR_TOKEN_URL": TOKEN_URL,
        "DFR_USERINFO_URL": USERINFO_URL,
        "DFR_CLIENT_ID": "test-client",
        "DFR_CLIENT_SECRET": SecretStr(CLIENT_SECRET),
        "DFR_REDIRECT_URI": "https://api.test/auth/callback",
        "FRONTEND_LOGIN_REDIRECT_URL": FRONTEND_URL,
    }.items():
        monkeypatch.setattr(auth.settings, name, value)
    monkeypatch.setattr(auth, "valid_states", {"s1"})  # a fresh pending-state set per test

    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)  # security.py reads this through get_settings()
    get_settings.cache_clear()

    upserts: list[dict] = []

    async def fake_upsert_user(session, **kwargs):
        upserts.append(kwargs)
        return SimpleNamespace(id=USER_ID, is_admin=kwargs["is_admin"])

    monkeypatch.setattr(auth.crud, "upsert_user", fake_upsert_user)

    app = FastAPI()
    app.include_router(auth.router)
    app.dependency_overrides[get_session] = lambda: object()  # the fake upsert never touches the session

    with respx.mock(assert_all_called=False) as dfr, TestClient(app) as client:
        dfr.post(TOKEN_URL).respond(json={"access_token": "dfr-access-token", "token_type": "Bearer"})
        dfr.get(USERINFO_URL).respond(json=DFR_USERINFO)
        yield Env(client, dfr, upserts)
    get_settings.cache_clear()


# --- happy path ----------------------------------------------------------------------------

def test_success_redirects_to_the_frontend_with_our_jwt_in_the_fragment(env):
    r = env.callback()
    assert r.status_code == 302
    location = r.headers["location"]
    assert location.startswith(FRONTEND_URL + "#")
    parsed = urlparse(location)
    assert parsed.query == ""  # nothing in the query string...
    fragment = parse_qs(parsed.fragment)
    token = fragment["access_token"][0]
    assert "access_token" not in parsed.query and token not in parsed.query and token not in parsed.path
    assert fragment["token_type"] == ["bearer"]  # ...it all lives in the fragment
    claims = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
    assert claims["sub"] == str(USER_ID)
    assert claims["is_admin"] is True  # role "PM"
    assert r.headers["cache-control"] == "no-store"
    assert token not in r.text  # and not in the body either


def test_an_existing_fragment_or_query_in_the_setting_is_handled(env, monkeypatch):
    monkeypatch.setattr(auth.settings, "FRONTEND_LOGIN_REDIRECT_URL", "https://app.test/done?src=login#old")
    location = env.callback().headers["location"]
    assert location.startswith("https://app.test/done?src=login#access_token=")
    assert "#old" not in location and location.count("#") == 1
    assert "access_token" not in urlparse(location).query


def test_empty_frontend_url_setting_is_500_with_a_short_message_and_no_token(env, monkeypatch):
    monkeypatch.setattr(auth.settings, "FRONTEND_LOGIN_REDIRECT_URL", "")
    r = env.callback()
    assert r.status_code == 500
    assert "not configured" in r.json()["detail"]
    assert "location" not in r.headers
    for secret in (CLIENT_SECRET, JWT_SECRET, "dfr-access-token", "access_token"):
        assert secret not in r.text


def test_whitespace_only_frontend_url_setting_is_also_500(env, monkeypatch):
    monkeypatch.setattr(auth.settings, "FRONTEND_LOGIN_REDIRECT_URL", "   ")
    assert env.callback().status_code == 500


@pytest.mark.parametrize(
    "extra",
    [
        {"redirect": "https://evil.com"},
        {"redirect_uri": "https://evil.com/steal", "next": "https://evil.com", "url": "//evil.com"},
        {"frontend_login_redirect_url": "https://evil.com", "return_to": "https://evil.com"},
    ],
)
def test_attacker_supplied_parameters_never_change_the_redirect_target(env, extra):
    r = env.callback(extra=extra)
    assert r.status_code == 302
    location = r.headers["location"]
    assert location.startswith(FRONTEND_URL + "#access_token=")
    assert "evil.com" not in location
    assert urlparse(location).netloc == "app.test"


def test_user_fields_are_mapped_to_the_users_table(env):
    env.callback()
    [call] = env.upserts
    assert call == {
        "discord_user_id": "9001",
        "username": "ada_l",
        "name": "Ada Lovelace",
        "avatar_url": "https://cdn.discordapp.com/avatars/9001/abc.png",
        "roles": ["PM", "Aero"],  # the NAMES (dict values), not the ids "111"/"222"
        "guilds": None,  # DFR sends none
        "is_admin": True,
    }


def test_token_exchange_matches_what_dfr_expects(env):
    env.callback(code="abc123")
    request = env.dfr.calls[0].request
    assert request.method == "POST" and str(request.url) == TOKEN_URL
    assert request.headers["content-type"].startswith("application/x-www-form-urlencoded")  # DFR: request.form
    form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
    assert form == {
        "grant_type": "authorization_code",
        "code": "abc123",
        "redirect_uri": "https://api.test/auth/callback",
        "client_id": "test-client",
        "client_secret": CLIENT_SECRET,
    }


def test_userinfo_is_called_with_the_bearer_token(env):
    env.callback()
    request = env.dfr.calls[1].request
    assert request.method == "GET" and str(request.url) == USERINFO_URL
    assert request.headers["authorization"] == "Bearer dfr-access-token"


@pytest.mark.parametrize(
    "roles, expected_admin",
    [
        ({"1": "lead"}, True),  # case-insensitive
        ({"1": "Aero", "2": "Lead"}, True),
        ({"1": "Aero", "2": "Member"}, False),
        ({"111": "Aero"}, False),
        ({}, False),
        (None, False),
    ],
)
def test_is_admin_comes_from_role_names(env, roles, expected_admin):
    info = {**DFR_USERINFO, "roles": roles}
    env.dfr.get(USERINFO_URL).respond(json=info)
    assert env.callback().status_code == 302
    assert env.upserts[0]["is_admin"] is expected_admin


def test_a_role_id_that_looks_like_an_admin_name_does_not_make_an_admin(env):
    # Keys are ids; only the values (names) count. A role *named* "Aero" with id "pm" is not an admin.
    env.dfr.get(USERINFO_URL).respond(json={**DFR_USERINFO, "roles": {"pm": "Aero"}})
    env.callback()
    assert env.upserts[0]["is_admin"] is False


def test_missing_display_name_is_passed_through_for_crud_to_fall_back(env):
    info = {k: v for k, v in DFR_USERINFO.items() if k != "discord_name"}
    env.dfr.get(USERINFO_URL).respond(json=info)
    env.callback()
    assert env.upserts[0]["name"] is None  # crud.upsert_user uses the username when name is empty


# --- state ---------------------------------------------------------------------------------

def test_state_can_only_be_used_once(env):
    assert env.callback().status_code == 302
    assert env.callback().status_code == 400
    assert len(env.upserts) == 1


@pytest.mark.parametrize("state, code", [(None, "c"), ("not-issued", "c"), ("", "c"), ("s1", None), ("s1", "")])
def test_bad_state_or_missing_code_is_400_and_calls_nobody(env, state, code):
    r = env.callback(state=state, code=code)
    assert r.status_code == 400
    assert env.dfr.calls.call_count == 0
    assert env.upserts == []


def test_login_issues_a_state_that_the_callback_accepts(env):
    auth.valid_states.clear()
    r = env.client.get("/auth/login", follow_redirects=False)
    sent = parse_qs(urlparse(r.headers["location"]).query)
    assert sent["redirect_uri"] == ["https://api.test/auth/callback"]
    assert env.callback(state=sent["state"][0]).status_code == 302


# --- failures talking to DFR ---------------------------------------------------------------

def test_token_exchange_rejected_is_502_without_secrets(env, caplog):
    env.dfr.post(TOKEN_URL).respond(401, json={"error": "invalid_client", "echo": CLIENT_SECRET})
    with caplog.at_level(logging.DEBUG):
        r = env.callback(code="super-secret-code")
    assert r.status_code == 502
    # The TestClient itself logs the inbound URL (which holds the code), so skip its "testserver" lines.
    logged = "\n".join(line for line in caplog.text.splitlines() if "testserver" not in line)
    for secret in (CLIENT_SECRET, "super-secret-code", "dfr-access-token"):
        assert secret not in r.text and secret not in logged
    assert "HTTP 401" in logged  # what we do log: the kind of failure
    assert env.upserts == []


@pytest.mark.parametrize(
    "token_response",
    [
        httpx.Response(200, json={"id_token": "x"}),  # no access_token
        httpx.Response(200, text="<html>not json</html>"),
        httpx.Response(200, json=["not", "an", "object"]),
        httpx.ConnectError("boom"),
        httpx.ReadTimeout("slow"),
    ],
)
def test_odd_token_responses_are_502(env, token_response):
    route = env.dfr.post(TOKEN_URL)
    if isinstance(token_response, Exception):
        route.mock(side_effect=token_response)
    else:
        route.mock(return_value=token_response)
    assert env.callback().status_code == 502
    assert env.upserts == []


def test_userinfo_failure_is_502_without_tokens(env, caplog):
    env.dfr.get(USERINFO_URL).respond(500, text="dfr-access-token leaked?")
    with caplog.at_level(logging.DEBUG):
        r = env.callback()
    assert r.status_code == 502
    assert "dfr-access-token" not in r.text and "dfr-access-token" not in caplog.text
    assert env.upserts == []


def test_userinfo_without_a_user_id_is_502(env):
    env.dfr.get(USERINFO_URL).respond(json={"discord_username": "nobody"})
    assert env.callback().status_code == 502
    assert env.upserts == []


def test_userinfo_that_is_not_an_object_is_502(env):
    env.dfr.get(USERINFO_URL).respond(json=["nope"])
    assert env.callback().status_code == 502


# --- role parsing --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw, expected",
    [
        ({"1": "PM", "2": "Aero"}, ["PM", "Aero"]),
        (["PM", "Aero"], ["PM", "Aero"]),
        (None, []),
        ("PM", []),
        ({}, []),
    ],
)
def test_role_names(raw, expected):
    assert auth._role_names(raw) == expected
