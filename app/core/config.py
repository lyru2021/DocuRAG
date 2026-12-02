"""应用配置模块。

集中声明环境变量和 `.env` 文件中的运行时配置。
"""
import os
from functools import lru_cache
from typing import Literal

from pydantic import SecretStr, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """应用运行配置。

    配置优先来自环境变量，其次读取项目根目录下的 `.env` 文件。
    这里集中声明运行时依赖的配置项，避免业务代码直接读取环境变量。
    """

    APP_NAME: str = "DocuRAG"
    APP_ENV: str = "development"
    DEBUG: bool = False
    UPLOAD_DIR: str = "data/uploads"

    DATABASE_URL: str
    REDIS_URL: str = "redis://localhost:6379/0"

    # Agent 模型配置：默认 Mock，避免意外产生 API 费用。
    LLM_PROVIDER: Literal["mock", "openai", "deepseek"] = "mock"

    OPENAI_API_KEY: SecretStr | None = None
    OPENAI_MODEL: str = "gpt-5-mini"

    # DeepSeek API：兼容 OpenAI Responses API。
    DEEPSEEK_API_KEY: SecretStr | None = None

    DEEPSEEK_MODEL: str = "deepseek-flash"

    DEEPSEEK_TIMEOUT_SECONDS: float = Field(
        default=30.0,
        ge=1.0,
        le=120.0,
    )

    # 单用户 MVP 的入口密钥；关闭鉴权仅用于本地测试。
    AUTH_ENABLED: bool = True
    DOCURAG_API_KEY: SecretStr | None = None

    # 单次模型请求超时，单位：秒。
    OPENAI_TIMEOUT_SECONDS: float = Field(default=30.0, ge=1.0, le=120.0)

    # 模型调用重试：仅对限流、超时与 5xx 生效，4xx 业务错误不重试。
    # 这里是"重试次数"，总尝试次数为 LLM_MAX_RETRIES + 1。
    LLM_MAX_RETRIES: int = Field(default=3, ge=0, le=10)

    # 指数退避的初始等待秒数；设为 0 时退避关闭（测试用）。
    LLM_RETRY_INITIAL_WAIT_SECONDS: float = Field(
        default=0.5,
        ge=0.0,
        le=30.0,
    )

    # 单轮 Agent 对话的 token 硬预算；超过后不再发起新的模型调用。
    AGENT_MAX_TOTAL_TOKENS: int = Field(default=60000, ge=1)

    # Agent 循环护栏：工具调用总数与模型轮数上限。
    # DeepSeek 实测每轮要消耗 2-3 次工具调用（search_papers 常被并排
    # 调两次），写死的 5 次会让正常问题也终止在 tool_limit_exceeded；
    # 10 次只防死循环，真正的成本上限由 AGENT_MAX_TOTAL_TOKENS 承担。
    AGENT_MAX_TOOL_CALLS: int = Field(default=10, ge=1)

    # 模型调用轮数上限；每一轮执行一批工具调用后回到模型。
    AGENT_MAX_LLM_CALLS: int = Field(default=8, ge=1)

    model_config = SettingsConfigDict(
        env_file=os.getenv("ENV_FILE", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    """返回缓存后的应用配置。

    Returns:
        Settings: 当前进程复用的配置对象。
    """

    return Settings()
