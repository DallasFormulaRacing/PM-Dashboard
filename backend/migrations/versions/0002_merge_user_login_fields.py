"""merge Discord-login fields into users

Adds the login columns (discord_username, roles, guilds, is_admin, last_login_at, updated_at) and makes
email optional, since Discord login doesn't supply one. Existing rows are kept: every new column is
nullable or has a default.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-15
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("users", "email", existing_type=sa.String(320), nullable=True)
    op.add_column("users", sa.Column("discord_username", sa.Text()))
    op.add_column("users", sa.Column("roles", postgresql.ARRAY(sa.Text())))
    op.add_column("users", sa.Column("guilds", postgresql.JSONB()))
    op.add_column("users", sa.Column("is_admin", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    op.add_column("users", sa.Column("last_login_at", sa.DateTime(timezone=True)))
    op.add_column(
        "users",
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_column("users", "updated_at")
    op.drop_column("users", "last_login_at")
    op.drop_column("users", "is_admin")
    op.drop_column("users", "guilds")
    op.drop_column("users", "roles")
    op.drop_column("users", "discord_username")
    # Fails if any user has no email (e.g. someone who only logged in with Discord): give them one first.
    op.alter_column("users", "email", existing_type=sa.String(320), nullable=False)
