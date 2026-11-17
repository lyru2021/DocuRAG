"""把模型调用用量写入 `llm_usage` 表。

设计约束（A5-T4）：**计量失败不能拖垮 LLM 调用**。
这里的所有异常都在本模块内吞掉并降级为 warning 日志，
调用方永远不会因为"记账失败"而拿不到模型回答。
"""

import json
import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session

from app.core.logging_config import ensure_stream_handler
from app.models.llm_usage import LLMUsageRecord


logger = ensure_stream_handler(
    logging.getLogger("docurag.agent.usage")
)


SessionFactory = Callable[[], Session]


def _default_session_factory() -> Session:
    """延迟导入 Session，避免本模块在导入期就依赖数据库配置。"""

    from app.db.session import SessionLocal

    return SessionLocal()


def record_llm_usage(
    *,
    provider: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    total_tokens: int,
    latency_ms: float,
    status: str,
    error_type: str | None = None,
    request_id: str | None = None,
    session_factory: SessionFactory | None = None,
) -> bool:
    """写入一条用量记录，返回是否成功。

    失败只记录 warning，**不抛出**——调用方不应感知记账故障。
    """

    factory = session_factory or _default_session_factory
    db: Session | None = None

    try:
        db = factory()

        db.add(
            LLMUsageRecord(
                request_id=request_id,
                provider=provider,
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=total_tokens,
                latency_ms=latency_ms,
                status=status,
                error_type=error_type,
            )
        )

        db.commit()

        return True

    except Exception as exc:
        _safe_rollback(db)

        # 只记录元数据，不记录 prompt 或回答正文。
        logger.warning(
            json.dumps(
                {
                    "event": "llm_usage_record_failed",
                    "request_id": request_id,
                    "provider": provider,
                    "model": model,
                    "status": status,
                    "error_type": type(exc).__name__,
                },
                ensure_ascii=False,
            )
        )

        return False

    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001 - 关闭失败同样不影响主流程
                pass


def _safe_rollback(db: Any) -> None:
    """尽力回滚，任何异常都不向上传播。"""

    if db is None:
        return

    try:
        db.rollback()
    except Exception:  # noqa: BLE001 - 连接已断时回滚必然失败
        pass
