"""add llm usage

Revision ID: a5b1c2d3e4f5
Revises: ef77a147eea7
Create Date: 2026-11-17 16:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a5b1c2d3e4f5'
down_revision: Union[str, Sequence[str], None] = 'ef77a147eea7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """创建模型调用用量流水表。"""

    op.create_table(
        "llm_usage",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=100), nullable=False),
        sa.Column(
            "input_tokens",
            sa.Integer(),
            server_default="0",
            nullable=False,
        ),
        sa.Column(
            "output_tokens",
            sa.Integer(),
            server_default="0",
            nullable=False,
        ),
        sa.Column(
            "total_tokens",
            sa.Integer(),
            server_default="0",
            nullable=False,
        ),
        sa.Column(
            "latency_ms",
            sa.Float(),
            server_default="0",
            nullable=False,
        ),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("error_type", sa.String(length=100), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )

    # 按请求排障。
    op.create_index(
        "ix_llm_usage_request_id",
        "llm_usage",
        ["request_id"],
    )

    # 成本统计按时间窗口聚合，需要独立索引。
    op.create_index(
        "ix_llm_usage_created_at",
        "llm_usage",
        ["created_at"],
    )


def downgrade() -> None:
    """删除用量流水表。"""

    op.drop_index(
        "ix_llm_usage_created_at",
        table_name="llm_usage",
    )

    op.drop_index(
        "ix_llm_usage_request_id",
        table_name="llm_usage",
    )

    op.drop_table("llm_usage")
