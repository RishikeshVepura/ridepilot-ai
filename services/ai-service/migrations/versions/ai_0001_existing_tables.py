"""Baseline existing AI Service tables without replacing existing data.

Revision ID: ai_0001
Revises:
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "ai_0001"
down_revision = None
branch_labels = None
depends_on = None


def _exists(name: str, required: set[str]) -> bool:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(name):
        return False
    present = {column["name"] for column in inspector.get_columns(name)}
    missing = required - present
    if missing:
        raise RuntimeError(f"Existing {name} is missing columns: {sorted(missing)}")
    return True


def upgrade() -> None:
    if not _exists(
        "chat_sessions",
        {"id", "user_id", "status", "quote_session_id", "booking_id", "created_at", "updated_at"},
    ):
        op.create_table(
            "chat_sessions",
            sa.Column("id", UUID(as_uuid=True), primary_key=True),
            sa.Column("user_id", sa.String(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("quote_session_id", UUID(as_uuid=True)),
            sa.Column("booking_id", UUID(as_uuid=True)),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )

    if not _exists(
        "chat_messages", {"id", "chat_session_id", "role", "content", "created_at"}
    ):
        op.create_table(
            "chat_messages",
            sa.Column("id", UUID(as_uuid=True), primary_key=True),
            sa.Column("chat_session_id", UUID(as_uuid=True), sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False),
            sa.Column("role", sa.String(), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_chat_messages_chat_session_id", "chat_messages", ["chat_session_id"])

    if not _exists(
        "approval_requests",
        {"id", "chat_session_id", "user_id", "capability_hash", "booking_id", "provider", "ride_type", "final_price", "currency", "verification_version", "status", "consumed", "created_at", "expires_at"},
    ):
        op.create_table(
            "approval_requests",
            sa.Column("id", UUID(as_uuid=True), primary_key=True),
            sa.Column("chat_session_id", UUID(as_uuid=True), sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", sa.String(), nullable=False),
            sa.Column("capability_hash", sa.String(length=64), nullable=False),
            sa.Column("booking_id", UUID(as_uuid=True), nullable=False),
            sa.Column("provider", sa.String(), nullable=False),
            sa.Column("ride_type", sa.String(), nullable=False),
            sa.Column("final_price", sa.Numeric(10, 2), nullable=False),
            sa.Column("currency", sa.String(length=3), nullable=False),
            sa.Column("verification_version", UUID(as_uuid=True), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("consumed", sa.Boolean(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_approval_requests_chat_session_id", "approval_requests", ["chat_session_id"])


def downgrade() -> None:
    # These tables may have existed before Alembic was installed. Their
    # ownership cannot be inferred safely, so a downgrade leaves them intact.
    pass
