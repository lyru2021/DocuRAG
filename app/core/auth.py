"""验证单用户 DocuRAG 的 HTTP API Key。"""

import secrets
from typing import Any

from fastapi import HTTPException, Request, status
from pydantic import SecretStr

from app.core.config import get_settings


def require_api_key(request: Request) -> None:
    """拒绝缺失或不正确的 API Key。"""

    settings = get_settings()

    if not settings.AUTH_ENABLED:
        # 仅允许在明确的测试环境中关闭鉴权。
        if settings.APP_ENV != "test":
            raise RuntimeError(
                "Disabling authentication is only allowed in test"
            )
        return

    configured = settings.DOCURAG_API_KEY

    # 配置不完整时禁止放行，而不是静默开放。
    if configured is None or not configured.get_secret_value():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication is not configured",
        )

    supplied = request.headers.get("X-API-Key", "")

    if not secrets.compare_digest(
        supplied,
        configured.get_secret_value(),
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key",
        )


def ensure_api_key(settings: Any) -> str | None:
    """取本次进程内可用的 API Key；未配置时临时生成一把并写回配置。

    存在的理由：本地 `.env` 经常只写 ``AUTH_ENABLED=true`` 而漏配
    ``DOCURAG_API_KEY``，此时 `require_api_key` 对**每个**请求返回 503
    （这是刻意的，不允许静默放行）。评测脚本因此一步都走不下去。

    这里选择"生成"而不是"关鉴权"：路由仍然真实校验请求头，
    密钥只在同一进程内有效、随进程销毁，不会在磁盘上留下任何东西，
    也不会把"能跑评测"和"关掉鉴权"绑在一起。

    Args:
        settings: 具备 ``AUTH_ENABLED`` / ``DOCURAG_API_KEY`` 的配置对象
            （真实 `Settings` 或测试替身）。

    Returns:
        str | None: 需要鉴权时返回可用密钥；关闭鉴权时返回 None。
    """

    if not getattr(settings, "AUTH_ENABLED", False):
        return None

    configured = getattr(settings, "DOCURAG_API_KEY", None)
    value = configured.get_secret_value() if configured is not None else ""

    if value.strip():
        return value

    value = secrets.token_urlsafe(24)
    settings.DOCURAG_API_KEY = SecretStr(value)

    return value
