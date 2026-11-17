"""记录每次模型调用的 token 用量与结果，用于成本核算。"""

from datetime import datetime

from sqlalchemy import DateTime, Float, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class LLMUsageRecord(Base):
    """一次模型调用的用量记录。

    与 `processing_jobs` 不同，这张表是**纯追加**的计量流水：
    不更新、不删除，只用于核算成本与统计失败率。
    """

    __tablename__ = "llm_usage"

    id: Mapped[int] = mapped_column(primary_key=True)

    # 关联 HTTP 请求；脱离请求的调用（如脚本）允许为空。
    request_id: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        index=True,
    )

    provider: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
    )

    model: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
    )

    input_tokens: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default="0",
    )

    output_tokens: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default="0",
    )

    # Provider 直接给出的总量；不靠 input + output 重算，避免口径不一致。
    total_tokens: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default="0",
    )

    latency_ms: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        server_default="0",
    )

    # success / error；失败调用没有用量，但同样需要留痕。
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
    )

    # 失败时的异常类型；成功时为 NULL。
    error_type: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
    )
