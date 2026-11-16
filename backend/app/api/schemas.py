"""Request and response bodies (Spring: the DTOs). Pydantic validates incoming JSON and answers 422 itself."""

import uuid
from datetime import datetime
from typing import Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.models import Priority, TaskStatus


class TaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=256)
    description: str = ""
    assignee_id: uuid.UUID | None = None
    priority: Priority = Priority.MEDIUM
    # Aware only: a naive time would be read as server-local time when the Discord embed is built.
    due_at: AwareDatetime | None = None


class TaskUpdate(BaseModel):
    """Send only the fields to change. due_at may be null (clears the date); the others may not."""

    title: str | None = Field(default=None, min_length=1, max_length=256)
    description: str | None = None
    priority: Priority | None = None
    status: TaskStatus | None = None
    due_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _check_fields(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("send at least one field to change")
        for name in self.model_fields_set - {"due_at"}:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class AssigneeUpdate(BaseModel):
    # Required but nullable: {"assignee_id": null} unassigns, and an empty body is a 422 rather than a surprise unassign.
    assignee_id: uuid.UUID | None


class AnnouncementCreate(BaseModel):
    title: str = Field(min_length=1, max_length=256)
    body: str = Field(min_length=1)
    channel_purpose: str = Field(default="announcements", min_length=1, max_length=64)
    scheduled_for: AwareDatetime | None = None


class DiscordLink(BaseModel):
    discord_user_id: str = Field(pattern=r"^\d{1,32}$")  # Discord snowflakes are numeric


class TaskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    description: str
    assignee_id: uuid.UUID | None
    created_by: uuid.UUID
    priority: Priority
    status: TaskStatus
    due_at: datetime | None
    created_at: datetime
    updated_at: datetime


class AnnouncementOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    body: str
    channel_purpose: str
    scheduled_for: datetime | None
    created_by: uuid.UUID
    created_at: datetime


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    email: str | None
    avatar_url: str | None
    discord_user_id: str | None
    is_admin: bool
