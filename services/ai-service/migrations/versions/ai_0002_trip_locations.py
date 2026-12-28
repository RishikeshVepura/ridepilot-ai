"""Add versioned pickup/drop-off state and UI action records.

Revision ID: ai_0002
Revises: ai_0001
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "ai_0002"
down_revision = "ai_0001"
branch_labels = None
depends_on = None


def _point_columns(role: str) -> list[sa.Column]:
    return [
        sa.Column(f"{role}_query", sa.Text()),
        sa.Column(f"{role}_kind", sa.String(32)),
        sa.Column(f"{role}_status", sa.String(32), nullable=False, server_default="MISSING"),
        sa.Column(f"{role}_source", sa.String(32)),
        sa.Column(f"{role}_stated_locality", sa.Text()),
        sa.Column(f"{role}_needed_detail", sa.Text()),
        sa.Column(f"{role}_search_generation", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(f"{role}_last_presented_generation", sa.Integer()),
        sa.Column(
            f"{role}_last_presented_message_id", UUID(as_uuid=True),
            sa.ForeignKey("chat_messages.id", ondelete="SET NULL"),
        ),
        sa.Column(f"{role}_selected_candidate_id", UUID(as_uuid=True)),
        sa.Column(f"{role}_lat", sa.Float(53)),
        sa.Column(f"{role}_lng", sa.Float(53)),
        sa.Column(f"{role}_label", sa.Text()),
        sa.Column(f"{role}_error_code", sa.String(64)),
        sa.Column(f"{role}_candidates", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
    ]


def upgrade() -> None:
    op.create_table(
        "trip_locations",
        sa.Column("chat_session_id", UUID(as_uuid=True), sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(32), nullable=False, server_default="WAITING_FOR_POINTS"),
        *_point_columns("pickup"),
        sa.Column("pickup_gps_accuracy_m", sa.Float(53)),
        sa.Column("pickup_gps_captured_at", sa.DateTime(timezone=True)),
        *_point_columns("dropoff"),
        sa.Column("pending_confirmation_version", sa.Integer()),
        sa.Column("pending_confirmation_message_id", UUID(as_uuid=True), sa.ForeignKey("chat_messages.id", ondelete="SET NULL")),
        sa.Column("confirmed_version", sa.Integer()),
        sa.Column("confirmed_pickup_dropoff", JSONB()),
        sa.Column("quote_session_id", UUID(as_uuid=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_table(
        "trip_location_actions",
        sa.Column("chat_session_id", UUID(as_uuid=True), sa.ForeignKey("trip_locations.chat_session_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("action_id", UUID(as_uuid=True), primary_key=True),
        sa.Column("action_type", sa.String(40), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("expected_version", sa.Integer(), nullable=False),
        sa.Column("result_version", sa.Integer()),
        sa.Column("turn_id", UUID(as_uuid=True)),
        sa.Column("continuation_status", sa.String(24)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("trip_location_actions")
    op.drop_table("trip_locations")
