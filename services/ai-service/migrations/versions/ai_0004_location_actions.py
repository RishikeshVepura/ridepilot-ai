"""Track nearby search anchors and UI action continuation replies.

Revision ID: ai_0004
Revises: ai_0003
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "ai_0004"
down_revision = "ai_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("trip_locations", sa.Column("dropoff_search_anchor_lat", sa.Float(53)))
    op.add_column("trip_locations", sa.Column("dropoff_search_anchor_lng", sa.Float(53)))
    op.add_column("trip_locations", sa.Column("dropoff_search_radius_m", sa.Integer()))
    op.add_column("trip_location_actions", sa.Column(
        "request_payload", JSONB(),
    ))
    op.add_column("trip_location_actions", sa.Column(
        "continuation_message_id", UUID(as_uuid=True),
        sa.ForeignKey("chat_messages.id", ondelete="SET NULL"),
    ))
    op.add_column("trip_location_actions", sa.Column(
        "continuation_retry_safe", sa.Boolean(), nullable=False,
        server_default=sa.true(),
    ))


def downgrade() -> None:
    op.drop_column("trip_location_actions", "continuation_retry_safe")
    op.drop_column("trip_location_actions", "continuation_message_id")
    op.drop_column("trip_location_actions", "request_payload")
    op.drop_column("trip_locations", "dropoff_search_radius_m")
    op.drop_column("trip_locations", "dropoff_search_anchor_lng")
    op.drop_column("trip_locations", "dropoff_search_anchor_lat")
