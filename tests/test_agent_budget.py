"""验证单轮 token 硬预算：超限停止继续调用，但不丢弃已付费的回答。"""

import pytest

from app.agent.llm_adapter import LLMResponse, LLMUsage
from app.agent.mock_llm import MockLLMAdapter
from app.agent.research_agent import ResearchAgent
from app.agent.tool_executor import ToolExecutor
from app.agent.tool_registry import RegisteredTool, ToolRegistry
from app.agent.tool_schemas import SearchChunksArgs, ToolCall


def build_agent(responses, *, max_total_tokens):
    """装配一个只含 search_chunks 的最小 Agent。"""

    registry = ToolRegistry()

    registry.register(
        RegisteredTool(
            name="search_chunks",
            description="Search chunks",
            args_model=SearchChunksArgs,
            handler=lambda args: [],
        )
    )

    return ResearchAgent(
        MockLLMAdapter(responses),
        ToolExecutor(registry),
        max_total_tokens=max_total_tokens,
    )


def usage_for(total_tokens: int) -> LLMUsage:
    """把总用量拆成输入/输出，保证两项都不越界。

    预算用例会故意构造 1、5 这种极小的总量；固定减 10 会得到负数，
    `LLMUsage` 的 `ge=0` 会直接拒绝构造，用例在夹具阶段就挂了。
    """

    output_tokens = min(10, total_tokens)

    return LLMUsage(
        input_tokens=total_tokens - output_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
    )


def tool_call_response(call_id: str, total_tokens: int) -> LLMResponse:
    """构造一次工具请求，并指定本轮用量。"""

    return LLMResponse(
        response_type="tool_calls",
        tool_calls=[
            ToolCall(
                call_id=call_id,
                name="search_chunks",
                arguments={"query": "model", "document_id": 1},
            )
        ],
        provider="mock",
        model="mock-budget",
        usage=usage_for(total_tokens),
    )


def final_response(total_tokens: int) -> LLMResponse:
    """构造最终回答，并指定本轮用量。"""

    return LLMResponse(
        response_type="final_answer",
        content="done",
        provider="mock",
        model="mock-budget",
        usage=usage_for(total_tokens),
    )


def test_budget_stops_before_next_model_call():
    """累计超预算且还没有最终回答时，必须停下而不是继续烧额度。"""

    agent = build_agent(
        [
            tool_call_response("call_1", 60),
            tool_call_response("call_2", 60),
            final_response(1),
        ],
        max_total_tokens=100,
    )

    result = agent.run("Find evidence")

    assert result.status == "budget_exceeded"
    assert result.answer is None
    assert result.llm_calls == 2
    assert result.total_tokens == 120
    # 第一轮工具照常执行，第二轮在预算检查处被拦下。
    assert result.tool_calls == 1
    assert result.error_type == "TokenBudgetExceeded"


def test_budget_does_not_discard_paid_final_answer():
    """已经拿到的最终回答不丢：token 已花，扔掉既不省钱也不更安全。"""

    agent = build_agent(
        [final_response(50)],
        max_total_tokens=10,
    )

    result = agent.run("Find evidence")

    assert result.status == "completed"
    assert result.answer == "done"
    assert result.total_tokens == 50


def test_budget_reached_exactly_still_stops():
    """恰好等于上限也视为用尽，避免"差一个 token"继续调用。"""

    agent = build_agent(
        [
            tool_call_response("call_1", 100),
            tool_call_response("call_2", 1),
        ],
        max_total_tokens=100,
    )

    result = agent.run("Find evidence")

    assert result.status == "budget_exceeded"
    assert result.llm_calls == 1


def test_no_budget_keeps_existing_behaviour():
    """未配置预算时不改变原有行为。"""

    agent = build_agent(
        [
            tool_call_response("call_1", 999_999),
            final_response(1),
        ],
        max_total_tokens=None,
    )

    result = agent.run("Find evidence")

    assert result.status == "completed"
    assert result.answer == "done"


@pytest.mark.parametrize("budget", [0, -1])
def test_non_positive_budget_rejected(budget):
    """预算是硬约束，非法值必须显式拒绝而不是静默失效。"""

    with pytest.raises(ValueError):
        build_agent([], max_total_tokens=budget)


def test_http_returns_200_when_budget_exceeded(client, monkeypatch):
    """超预算是保护生效，不是服务故障，HTTP 必须是 200。"""

    from types import SimpleNamespace

    from app.api.agent import get_llm_adapter
    from app.agent.llm_adapter import LLMUsage
    from app.main import app

    responses = [
        tool_call_response("call_http_1", 5),
    ]

    monkeypatch.setattr(
        "app.api.agent.get_settings",
        lambda: SimpleNamespace(
            AGENT_MAX_TOTAL_TOKENS=1,
            AGENT_MAX_TOOL_CALLS=10,
            AGENT_MAX_LLM_CALLS=8,
        ),
    )

    app.dependency_overrides[get_llm_adapter] = (
        lambda: MockLLMAdapter(responses)
    )

    try:
        response = client.post(
            "/agent/query",
            json={"question": "Find supporting evidence"},
        )
    finally:
        app.dependency_overrides.pop(get_llm_adapter, None)

    assert response.status_code == 200

    body = response.json()

    assert body["status"] == "budget_exceeded"
    assert body["answer"] is None
    assert body["total_tokens"] == 5


def test_tool_call_response_uses_declared_usage():
    """确保夹具本身没有写错用量，否则预算用例会假通过。"""

    response = tool_call_response("call_usage", 60)

    assert isinstance(response.usage, LLMUsage)
    assert response.usage.total_tokens == 60
