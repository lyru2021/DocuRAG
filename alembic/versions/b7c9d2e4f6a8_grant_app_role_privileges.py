"""grant app role privileges

Revision ID: b7c9d2e4f6a8
Revises: a5b1c2d3e4f5
Create Date: 2026-11-17 16:34:00.000000

应用账号（DATABASE_URL）与迁移账号（MIGRATION_DATABASE_URL）是两个角色。
Alembic 用迁移账号建表，新表的 owner 是迁移账号，应用账号默认没有任何权限：
写入 `llm_usage` 会直接抛 `InsufficientPrivilege`。

而 A5 的记账按"计量失败不能拖垮主流程"设计，会把这条错误降级成 warning。
结果是**表永远是空的，接口却一切正常**——权限问题被完全掩盖。
因此必须在数据库层一次性补齐，而不是指望调用方发现。

本迁移做两件事：

1. 给已存在的表与序列补授权：修复 `llm_usage`，同时补齐历史上
   由迁移账号创建、但应用账号可能缺失权限的表。
2. 设置 DEFAULT PRIVILEGES，让**以后**由迁移账号新建的表/序列自动继承权限。
   没有这一步，下一次加表会重复踩同一个坑。

默认权限（ALTER DEFAULT PRIVILEGES）只对**当前角色**后续创建的对象生效，
所以本迁移必须继续用迁移账号执行（`alembic/env.py` 就是这么装配的）。
如果将来改为超级用户跑迁移，这里需要显式加 `FOR ROLE docurag_migrator`。

用角色存在性检查做保护：CI 或他人环境若没有 `docurag_app`
（例如用单一超级用户跑测试），迁移应无副作用地通过，而不是报错中断。
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b7c9d2e4f6a8'
down_revision: Union[str, Sequence[str], None] = 'a5b1c2d3e4f5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# 运行时应用账号；与 .env 的 DATABASE_URL 保持一致。
APP_ROLE = "docurag_app"


def _app_role_exists() -> bool:
    """判断当前数据库实例里是否存在运行时角色。"""

    return bool(
        op.get_bind()
        .execute(
            sa.text("SELECT 1 FROM pg_roles WHERE rolname = :role"),
            {"role": APP_ROLE},
        )
        .scalar()
    )


def upgrade() -> None:
    """为运行时账号补齐已有对象权限，并设置默认权限。"""

    if not _app_role_exists():
        return

    # 已有对象：修复 llm_usage 以及历史上可能的授权缺口。
    op.execute(f"GRANT USAGE ON SCHEMA public TO {APP_ROLE}")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE "
        f"ON ALL TABLES IN SCHEMA public TO {APP_ROLE}"
    )
    op.execute(
        "GRANT USAGE, SELECT "
        f"ON ALL SEQUENCES IN SCHEMA public TO {APP_ROLE}"
    )

    # 未来对象：由迁移账号新建的表/序列自动继承，避免再次踩坑。
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {APP_ROLE}"
    )
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"GRANT USAGE, SELECT ON SEQUENCES TO {APP_ROLE}"
    )


def downgrade() -> None:
    """撤销默认权限，并只回收 `llm_usage` 上的授权。

    **刻意不做全量回收**：`ON ALL TABLES` 授权时无法区分"本迁移新给的"
    与"该表本来就有的"，全量 REVOKE 可能让一个正常运行的数据库突然写不进去。
    权限不是数据，无法还原到迁移前的精确状态，因此这里只撤销确定属于本迁移的部分。
    """

    if not _app_role_exists():
        return

    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM {APP_ROLE}"
    )
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"REVOKE USAGE, SELECT ON SEQUENCES FROM {APP_ROLE}"
    )
    op.execute(
        f"REVOKE SELECT, INSERT, UPDATE, DELETE ON llm_usage FROM {APP_ROLE}"
    )
    op.execute(
        f"REVOKE USAGE, SELECT ON SEQUENCE llm_usage_id_seq FROM {APP_ROLE}"
    )
