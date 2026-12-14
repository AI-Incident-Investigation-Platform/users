"""display_name_trgm

Revision ID: 862e6ae4ba0a
Revises: 326417f002fb
Create Date: 2026-12-14 01:39:01.258707

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '862e6ae4ba0a'
down_revision: Union[str, Sequence[str], None] = '326417f002fb'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.create_index(
        "ix_users_display_trgm", "users",
        [sa.literal_column("lower(display_name) gin_trgm_ops")],
        postgresql_using="gin",
    )


def downgrade() -> None:
    op.drop_index("ix_users_display_trgm", table_name="users")
