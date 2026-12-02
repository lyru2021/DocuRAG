"""提供基于 LangGraph 的跨论文研究接口。

与 `/agent/query` 的区别：

- `/agent/query` 让模型自主决定调用哪些工具，回答文本只做引用存在性核验；
- `/agent/research` 走固定工作流（规划 → 检索 → 字段分类 → 事实抽取 →
  引文逐字核验 → 证据矩阵 → 覆盖度判断 → 补检 → 报告），
  每个研究陈述都必须能在数据库原文中找到逐字引文，否则不进矩阵。

两个接口并存，便于对比"模型自主"与"流程受控"两种形态。
"""

import json
import logging
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status

from app.agent.fact_extractor import FactExtractor
from app.agent.llm_adapter import LLMAdapter
from app.agent.paper_tools import build_paper_tool_registry
from app.agent.research_graph import (
    build_research_graph,
    initial_research_state,
)
from app.agent.research_planner import ResearchPlanningError
from app.agent.tool_executor import ToolExecutor
from app.api.agent import (
    get_llm_adapter,
    get_tool_session_factory,
)
from app.core.config import get_settings
from app.core.logging_config import ensure_stream_handler
from app.core.request_logging import request_id_context
from app.schemas.agent_research import (
    AgentResearchRequest,
    AgentResearchResponse,
    ResearchStep,
    ResearchUsage,
)


logger = ensure_stream_handler(
    logging.getLogger("docurag.agent.research")
)


router = APIRouter(prefix="/agent", tags=["agent"])

MOCK_DEGRADED_REASON = "mock_provider_no_fact_extraction"

MOCK_DEGRADED_NOTE = (
    "\n\n注意：当前 LLM_PROVIDER=mock，本次未执行事实抽取，"
    "因此不存在任何通过引文核验的研究陈述。"
    "证据矩阵中所有字段状态均为 not_searched/insufficient，"
    "只能作为候选检索结果，不能作为研究结论。"
)


@dataclass(frozen=True)
class ResearchRunner:
    """打包编译后的工作流与其能力标记。"""

    graph: Any
    fact_extraction_enabled: bool


def get_fact_extractor(
    llm: LLMAdapter = Depends(get_llm_adapter),
) -> FactExtractor | None:
    """按 provider 决定是否启用事实抽取。

    Mock 适配器返回的是自然语言，不是事实 JSON，交给 `FactExtractor`
    必然抛 `FactExtractionError`。而 `LLM_PROVIDER=mock` 正是默认配置，
    所以这里必须显式降级，否则接口在默认配置下 100% 失败。
    """

    settings = get_settings()

    if settings.LLM_PROVIDER == "mock":
        return None

    return FactExtractor(llm)


def get_research_runner(
    session_factory=Depends(get_tool_session_factory),
    fact_extractor: FactExtractor | None = Depends(
        get_fact_extractor
    ),
) -> ResearchRunner:
    """为单次请求装配工作流。

    ToolExecutor 带调用计数与 call_id 去重状态，必须按请求新建，
    不能跨请求复用。
    """

    registry = build_paper_tool_registry(session_factory)

    executor = ToolExecutor(
        registry,
        max_calls=get_settings().AGENT_MAX_TOOL_CALLS,
        max_output_chars=10000,
    )

    return ResearchRunner(
        graph=build_research_graph(
            executor,
            fact_extractor,
        ),
        fact_extraction_enabled=fact_extractor is not None,
    )


def _planning_failed(exc: Exception, answer: str | None) -> HTTPException:
    """把规划失败映射为 422：问题无法转成可靠检索计划属于客户端错误。"""

    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail={
            "error": "planning_failed",
            "detail": str(exc),
            "answer": answer,
            "request_id": request_id_context.get(),
        },
    )


@router.post(
    "/research",
    response_model=AgentResearchResponse,
)
def run_research(
    request: AgentResearchRequest,
    runner: ResearchRunner = Depends(get_research_runner),
) -> AgentResearchResponse:
    """执行一次受控的跨论文研究工作流。"""

    try:
        state = runner.graph.invoke(
            initial_research_state(request.question)
        )

    # A1 之后规划失败不再抛异常，而是返回 planning_failed 状态。
    # 这里仍然保留异常分支：防御未来有人绕过 plan_node 直接调用规划器。
    except ResearchPlanningError as exc:
        logger.info(
            json.dumps(
                {
                    "event": "agent_research",
                    "request_id": request_id_context.get(),
                    "status": "planning_failed",
                    "degraded_reason": None,
                },
                ensure_ascii=False,
            )
        )

        raise _planning_failed(exc, None) from exc

    except Exception as exc:
        # 只记录异常类型，不把 traceback 或正文写进响应。
        logger.exception(
            json.dumps(
                {
                    "event": "agent_research",
                    "request_id": request_id_context.get(),
                    "status": "error",
                    "error_type": type(exc).__name__,
                },
                ensure_ascii=False,
            )
        )

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "error": "research_failed",
                "error_type": type(exc).__name__,
                "request_id": request_id_context.get(),
            },
        ) from exc

    answer = state["answer"] or ""

    if state["status"] == "planning_failed":
        detail = next(
            (
                step["detail"]
                for step in state["steps"]
                if step["step"] == "plan"
                and step["status"] == "failed"
            ),
            "planning failed",
        )

        logger.info(
            json.dumps(
                {
                    "event": "agent_research",
                    "request_id": request_id_context.get(),
                    "status": "planning_failed",
                    "degraded_reason": None,
                },
                ensure_ascii=False,
            )
        )

        raise _planning_failed(
            ResearchPlanningError(detail),
            answer,
        )

    degraded_reason = (
        None
        if runner.fact_extraction_enabled
        else MOCK_DEGRADED_REASON
    )

    if degraded_reason is not None:
        answer += MOCK_DEGRADED_NOTE

    usage = state.get("extraction_usage") or {}

    logger.info(
        json.dumps(
            {
                "event": "agent_research",
                "request_id": request_id_context.get(),
                "status": state["status"],
                "tool_calls": state["tool_calls"],
                "supplementary_searches": state[
                    "supplementary_searches"
                ],
                "evidence_count": len(state["evidence"]),
                "matrix_rows": len(state["evidence_matrix"]),
                "degraded_reason": degraded_reason,
            },
            ensure_ascii=False,
        )
    )

    return AgentResearchResponse(
        status=state["status"],
        answer=answer,
        tool_calls=state["tool_calls"],
        evidence_matrix=state["evidence_matrix"],
        evidence_judgement=state["evidence_judgement"],
        steps=[
            ResearchStep(**step)
            for step in state["steps"]
        ],
        usage=ResearchUsage(
            input_tokens=usage.get("input_tokens", 0),
            output_tokens=usage.get("output_tokens", 0),
            total_tokens=usage.get("total_tokens", 0),
            latency_ms=usage.get("latency_ms", 0.0),
        ),
        degraded_reason=degraded_reason,
    )
