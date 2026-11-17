"""定义跨论文研究接口的请求与响应模型。"""

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class AgentResearchRequest(BaseModel):
    """一次跨论文研究请求。

    `thread_id` 目前只做格式校验，不参与执行：LangGraph 尚未配置
    checkpointer，多轮记忆在 A6 才启用。现在接收它是为了固定客户端契约，
    避免以后加参数时破坏已有调用方。
    """

    question: str = Field(
        min_length=1,
        max_length=2000,
    )
    thread_id: str | None = Field(
        default=None,
        max_length=64,
    )

    @field_validator("question")
    @classmethod
    def reject_blank_question(cls, value: str) -> str:
        """纯空白问题在入口就拒绝。

        `initial_research_state()` 会为空白问题抛 `ValueError`，
        那会穿过路由落进 500 分支——属于客户端输入错误，必须是 422。
        """

        if not value.strip():
            raise ValueError("question must not be blank")

        return value


class ResearchStep(BaseModel):
    """返回工作流中一个节点的执行结果。"""

    step: str
    status: Literal["success", "failed", "skipped"]
    detail: str


class ResearchUsage(BaseModel):
    """汇总事实抽取阶段的模型用量。

    只统计事实抽取器实际消耗的 token。`/agent/research` 不跑模型自主
    工具循环，所以这里没有工具调用产生的用量。
    """

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    latency_ms: float = 0.0


class AgentResearchResponse(BaseModel):
    """返回研究结论、证据矩阵与逐步执行记录。

    注意 `status` 不包含 `planning_failed`：规划失败按客户端错误返回
    422，不会出现在 200 响应里。
    """

    status: Literal[
        "quote_verified",
        "partial_evidence",
        "insufficient_evidence",
    ]
    answer: str
    tool_calls: int = 0
    evidence_matrix: list[dict[str, Any]] = Field(
        default_factory=list
    )
    evidence_judgement: dict[str, Any] = Field(
        default_factory=dict
    )
    steps: list[ResearchStep] = Field(default_factory=list)
    usage: ResearchUsage = Field(default_factory=ResearchUsage)
    degraded_reason: str | None = None
