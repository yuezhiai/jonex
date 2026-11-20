"""span content snapshot: parsed_spans.caption / footnote / list_items

Revision ID: 0002_span_content_snapshot
Revises: 0001_span_projection
Create Date: 2026-09-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_span_content_snapshot"
down_revision = "0001_span_projection"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("parsed_spans", sa.Column("caption", sa.Text(), nullable=True))
    op.add_column("parsed_spans", sa.Column("footnote", sa.Text(), nullable=True))
    op.add_column("parsed_spans", sa.Column("list_items", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("parsed_spans", "list_items")
    op.drop_column("parsed_spans", "footnote")
    op.drop_column("parsed_spans", "caption")
