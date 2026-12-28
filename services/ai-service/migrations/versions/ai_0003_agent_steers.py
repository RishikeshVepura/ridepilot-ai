"""Add durable agent steering events.

Revision ID: ai_0003
Revises: ai_0002
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "ai_0003"
down_revision = "ai_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_steer_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("chat_session_id", UUID(as_uuid=True), sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("event_type", sa.String(64), nullable=False),
        sa.Column("source_key", sa.String(128), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("coalesce_key", sa.String(128)),
        sa.Column("status", sa.String(24), nullable=False, server_default="PENDING"),
        sa.Column("claim_token", UUID(as_uuid=True)),
        sa.Column("claim_applied", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("claim_expires_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("chat_session_id", "source_key", name="uq_agent_steer_source"),
    )
    op.create_index("ix_agent_steer_events_chat_session_id", "agent_steer_events", ["chat_session_id"])


def downgrade() -> None:
    op.drop_index("ix_agent_steer_events_chat_session_id", table_name="agent_steer_events")
    op.drop_table("agent_steer_events")
