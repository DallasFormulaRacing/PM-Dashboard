"""Endpoint tests. The app talks to a throwaway SQLite file through the async engine (aiosqlite); the rows are
seeded through a plain sync engine on the same file. Redis is never touched: `dispatched` stubs the dispatcher."""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import Session

from app.api.deps import get_session
from app.api.main import app
from app.config import get_settings
from app.db import Base, make_async_session_factory
from app.models import MessageKind, OutboundMessage, Task, User
from app.security import create_access_token


@pytest.fixture
def api(tmp_path, monkeypatch, dispatched):
    monkeypatch.setenv("JWT_SECRET", "test-secret-test-secret-test-secret-123")
    get_settings.cache_clear()

    path = tmp_path / "api.db"
    sync_engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(sync_engine)
    with Session(sync_engine) as s:
        users = {
            "admin": User(name="Ada Admin", discord_user_id="1", is_admin=True),
            "bob": User(name="Bob", discord_user_id="2"),
            "carol": User(name="Carol", discord_user_id="3"),
        }
        s.add_all(users.values())
        s.commit()
        ids = {k: u.id for k, u in users.items()}

    async_engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    factory = make_async_session_factory(async_engine)

    async def override_session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    with TestClient(app) as client:
        client.ids = ids
        client.sync_engine = sync_engine
        client.dispatched = dispatched
        yield client
    app.dependency_overrides.clear()
    get_settings.cache_clear()
    sync_engine.dispose()


def auth(api, who: str) -> dict:
    return {"Authorization": f"Bearer {create_access_token(str(api.ids[who]), who == 'admin')}"}


def outbox(api) -> list[OutboundMessage]:
    with Session(api.sync_engine) as s:
        return list(s.scalars(select(OutboundMessage).order_by(OutboundMessage.created_at)))


def make_task(api, **extra) -> dict:
    r = api.post("/tasks", json={"title": "Wire harness", **extra}, headers=auth(api, "admin"))
    assert r.status_code == 201, r.text
    return r.json()


# --- authentication -----------------------------------------------------------------------

def test_missing_or_bad_token_is_401(api):
    assert api.post("/tasks", json={"title": "x"}).status_code == 401
    assert api.post("/tasks", json={"title": "x"}, headers={"Authorization": "Bearer nonsense"}).status_code == 401


def test_token_for_unknown_user_is_401(api):
    token = create_access_token(str(uuid.uuid4()), True)
    assert api.post("/tasks", json={"title": "x"}, headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_non_admin_cannot_create(api):
    assert api.post("/tasks", json={"title": "x"}, headers=auth(api, "bob")).status_code == 403
    assert api.post("/announcements", json={"title": "x", "body": "y"}, headers=auth(api, "bob")).status_code == 403


# --- POST /tasks ---------------------------------------------------------------------------

def test_create_task_with_assignee_queues_dm_from_jwt_user(api):
    task = make_task(api, assignee_id=str(api.ids["bob"]), priority="high")
    assert task["assignee_id"] == str(api.ids["bob"])
    assert task["created_by"] == str(api.ids["admin"])  # from the token, not the body
    assert task["status"] == "todo" and task["priority"] == "high"

    [msg] = outbox(api)
    assert msg.kind == MessageKind.TASK_ASSIGNED
    assert msg.sender_id == api.ids["admin"] and msg.recipient_user_id == api.ids["bob"]
    assert api.dispatched == [str(msg.id)]  # queued after the commit


def test_create_task_unknown_assignee_is_404_and_saves_nothing(api):
    r = api.post("/tasks", json={"title": "x", "assignee_id": str(uuid.uuid4())}, headers=auth(api, "admin"))
    assert r.status_code == 404
    with Session(api.sync_engine) as s:
        assert s.scalars(select(Task)).all() == []


def test_naive_due_date_is_422(api):
    r = api.post("/tasks", json={"title": "x", "due_at": "2026-12-01T10:00:00"}, headers=auth(api, "admin"))
    assert r.status_code == 422


# --- PATCH /tasks/{id} ---------------------------------------------------------------------

def test_admin_edits_task_and_assignee_is_notified(api):
    task = make_task(api, assignee_id=str(api.ids["bob"]))
    r = api.patch(f"/tasks/{task['id']}", json={"title": "Wire harness v2", "priority": "low"},
                  headers=auth(api, "admin"))
    assert r.status_code == 200 and r.json()["title"] == "Wire harness v2"
    kinds = [m.kind for m in outbox(api)]
    assert kinds == [MessageKind.TASK_ASSIGNED, MessageKind.TASK_UPDATED]


def test_assignee_can_change_only_status(api):
    task = make_task(api, assignee_id=str(api.ids["bob"]))
    url = f"/tasks/{task['id']}"
    ok = api.patch(url, json={"status": "in_progress"}, headers=auth(api, "bob"))
    assert ok.status_code == 200 and ok.json()["status"] == "in_progress"
    assert api.patch(url, json={"title": "mine now"}, headers=auth(api, "bob")).status_code == 403
    assert api.patch(url, json={"status": "done", "priority": "low"}, headers=auth(api, "bob")).status_code == 403


def test_someone_else_cannot_change_status(api):
    task = make_task(api, assignee_id=str(api.ids["bob"]))
    assert api.patch(f"/tasks/{task['id']}", json={"status": "done"}, headers=auth(api, "carol")).status_code == 403


def test_patch_validation_and_noop(api):
    task = make_task(api, assignee_id=str(api.ids["bob"]))
    url, admin = f"/tasks/{task['id']}", auth(api, "admin")
    assert api.patch(url, json={}, headers=admin).status_code == 422
    assert api.patch(url, json={"title": None}, headers=admin).status_code == 422
    assert api.patch(f"/tasks/{uuid.uuid4()}", json={"status": "done"}, headers=admin).status_code == 404
    before = len(outbox(api))
    assert api.patch(url, json={"status": "todo"}, headers=admin).status_code == 200  # already todo
    assert len(outbox(api)) == before  # no spurious DM


def test_admin_can_clear_due_date(api):
    task = make_task(api, due_at="2026-12-01T10:00:00Z")
    assert task["due_at"] is not None
    r = api.patch(f"/tasks/{task['id']}", json={"due_at": None}, headers=auth(api, "admin"))
    assert r.status_code == 200 and r.json()["due_at"] is None


# --- PUT /tasks/{id}/assignee --------------------------------------------------------------

def test_reassign_and_unassign(api):
    task = make_task(api, assignee_id=str(api.ids["bob"]))
    url, admin = f"/tasks/{task['id']}/assignee", auth(api, "admin")

    r = api.put(url, json={"assignee_id": str(api.ids["carol"])}, headers=admin)
    assert r.status_code == 200 and r.json()["assignee_id"] == str(api.ids["carol"])
    assert [m.kind for m in outbox(api)] == [
        MessageKind.TASK_ASSIGNED, MessageKind.TASK_UNASSIGNED, MessageKind.TASK_ASSIGNED]

    r = api.put(url, json={"assignee_id": None}, headers=admin)
    assert r.status_code == 200 and r.json()["assignee_id"] is None

    assert api.put(url, json={}, headers=admin).status_code == 422  # missing key is not "unassign"
    assert api.put(url, json={"assignee_id": str(uuid.uuid4())}, headers=admin).status_code == 404
    assert api.put(url, json={"assignee_id": None}, headers=auth(api, "bob")).status_code == 403


# --- POST /announcements -------------------------------------------------------------------

def test_announcement_author_comes_from_jwt(api):
    r = api.post("/announcements", json={"title": "Shop day", "body": "Saturday 9am"}, headers=auth(api, "admin"))
    assert r.status_code == 201
    assert r.json()["created_by"] == str(api.ids["admin"])
    [msg] = outbox(api)
    assert msg.kind == MessageKind.ANNOUNCEMENT and msg.sender_id == api.ids["admin"]
    assert api.dispatched == [str(msg.id)]


def test_scheduled_announcement_is_not_dispatched_yet(api):
    r = api.post("/announcements",
                 json={"title": "t", "body": "b", "scheduled_for": "2099-01-01T00:00:00Z"}, headers=auth(api, "admin"))
    assert r.status_code == 201
    assert len(outbox(api)) == 1 and api.dispatched == []


# --- PUT /users/{id}/discord ---------------------------------------------------------------

def test_link_discord_clears_dm_channel_only_when_id_changes(api):
    bob = api.ids["bob"]
    with Session(api.sync_engine) as s:
        s.get(User, bob).discord_dm_channel_id = "dm-1"
        s.commit()
    url, admin = f"/users/{bob}/discord", auth(api, "admin")

    same = api.put(url, json={"discord_user_id": "2"}, headers=admin)
    assert same.status_code == 200
    with Session(api.sync_engine) as s:
        assert s.get(User, bob).discord_dm_channel_id == "dm-1"  # unchanged id: keep the cached DM channel

    changed = api.put(url, json={"discord_user_id": "999"}, headers=admin)
    assert changed.status_code == 200 and changed.json()["discord_user_id"] == "999"
    with Session(api.sync_engine) as s:
        user = s.get(User, bob)
        assert user.discord_user_id == "999" and user.discord_dm_channel_id is None


def test_link_discord_errors(api):
    admin = auth(api, "admin")
    url = f"/users/{api.ids['bob']}/discord"
    assert api.put(url, json={"discord_user_id": "3"}, headers=admin).status_code == 409  # carol has it
    assert api.put(url, json={"discord_user_id": "abc"}, headers=admin).status_code == 422
    assert api.put(f"/users/{uuid.uuid4()}/discord", json={"discord_user_id": "5"}, headers=admin).status_code == 404
    assert api.put(url, json={"discord_user_id": "5"}, headers=auth(api, "bob")).status_code == 403
