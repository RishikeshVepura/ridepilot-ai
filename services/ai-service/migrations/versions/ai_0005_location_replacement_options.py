"""Store the current chat location replacement options.

Revision ID: ai_0005
Revises: ai_0004
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "ai_0005"
down_revision = "ai_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("trip_locations", sa.Column("location_replacement_options", JSONB()))


def downgrade() -> None:
    op.drop_column("trip_locations", "location_replacement_options")
