"""Create swarm_challenge_model table

Revision ID: d16a981b50fc
Revises:
Create Date: 2026-08-14

"""

import sqlalchemy as sa

from CTFd.plugins.migrations import get_all_tables

# revision identifiers, used by Alembic.
revision = "d16a981b50fc"
down_revision = None
branch_labels = None
depends_on = None


def upgrade(op=None):
    tables = get_all_tables(op)
    if "swarm_challenge_model" not in tables:
        op.create_table(
            "swarm_challenge_model",
            sa.Column(
                "id",
                sa.Integer(),
                sa.ForeignKey("challenges.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column("docker_image", sa.String(length=256), nullable=False),
            sa.Column("container_port", sa.Integer(), nullable=False),
            sa.Column("ttl_seconds", sa.Integer(), nullable=False),
            sa.Column("cpu_limit", sa.Float(), nullable=False),
            sa.Column("mem_limit_mb", sa.Integer(), nullable=False),
        )


def downgrade(op=None):
    tables = get_all_tables(op)
    if "swarm_challenge_model" in tables:
        op.drop_table("swarm_challenge_model")
