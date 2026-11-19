"""Task endpoints. Each one: check who's calling, load what it needs, call the matching function in
app.messaging.async_service, then commit. The service functions never commit; that's our job here."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_admin
from app.api.schemas import AssigneeUpdate, TaskCreate, TaskOut, TaskUpdate
from app.db import get_db
from app.messaging import async_service
from app.messaging.payloads import PayloadTooLarge
from app.models import Task, User

router = APIRouter(prefix="/tasks", tags=["tasks"])


async def _task_or_404(session: AsyncSession, task_id: uuid.UUID) -> Task:
    task = await session.get(Task, task_id)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Task not found")
    return task


async def _user_or_404(session: AsyncSession, user_id: uuid.UUID, what: str) -> User:
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{what} not found")
    return user


async def _rollback_and_422(session: AsyncSession, exc: PayloadTooLarge) -> HTTPException:
    await session.rollback()  # the service already flushed the new rows; discard them
    return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc))


@router.post("", response_model=TaskOut, status_code=status.HTTP_201_CREATED)
async def create_task(
    body: TaskCreate,
    admin: User = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> Task:
    assignee = await _user_or_404(session, body.assignee_id, "Assignee") if body.assignee_id else None
    try:
        task = await async_service.create_task(
            session,
            creator=admin,
            title=body.title,
            description=body.description,
            assignee=assignee,
            priority=body.priority,
            due_at=body.due_at,
        )
    except PayloadTooLarge as exc:
        raise await _rollback_and_422(session, exc) from None
    await session.commit()
    return task


@router.patch("/{task_id}", response_model=TaskOut)
async def update_task(
    task_id: uuid.UUID,
    body: TaskUpdate,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> Task:
    task = await _task_or_404(session, task_id)
    changes = body.model_dump(exclude_unset=True)

    if not user.is_admin:
        # A non-admin may only move the status of a task assigned to them.
        if task.assignee_id != user.id or set(changes) - {"status"}:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You can only change the status of your own tasks")

    changed = False
    for field, value in changes.items():
        if getattr(task, field) != value:
            setattr(task, field, value)
            changed = True
    if not changed:
        return task  # nothing to save, and no point DMing the assignee about a non-change

    try:
        await async_service.task_changed(session, task=task, actor=user)
    except PayloadTooLarge as exc:
        raise await _rollback_and_422(session, exc) from None
    await session.commit()
    return task


@router.put("/{task_id}/assignee", response_model=TaskOut)
async def set_assignee(
    task_id: uuid.UUID,
    body: AssigneeUpdate,
    admin: User = Depends(require_admin),
    session: AsyncSession = Depends(get_db),
) -> Task:
    task = await _task_or_404(session, task_id)
    assignee = await _user_or_404(session, body.assignee_id, "Assignee") if body.assignee_id else None
    try:
        await async_service.assign_task(session, task=task, assignee=assignee, actor=admin)
    except PayloadTooLarge as exc:
        raise await _rollback_and_422(session, exc) from None
    await session.commit()
    return task
