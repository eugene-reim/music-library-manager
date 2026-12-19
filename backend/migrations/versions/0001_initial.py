"""baseline catalog artists

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-19 00:00:00 UTC

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from backend.schema_compat import check_artists_table_compatibility

revision: str = "0001_initial"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "artists" in inspector.get_table_names():
        compatible, reason = check_artists_table_compatibility(inspector)
        if not compatible:
            raise RuntimeError(
                f"existing artists table is incompatible with baseline migration: {reason}"
            )
        return
    op.create_table(
        "artists",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("name_key", sa.Text(), nullable=False),
        sa.Column("musicbrainz_id", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.UniqueConstraint("name_key", name="uq_artists_name_key"),
    )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    if "artists" not in tables:
        return
    if "schema_meta" in tables:
        raise RuntimeError("refusing to drop artists table from existing worker catalog")
    op.drop_table("artists")
