"""Agent 循环护栏（工具调用数 / 模型轮数）的配置与接线测试。

A6 首次付费试跑的实测结论：路由写死 `max_calls=5` 时，DeepSeek
（每轮消耗 2-3 次工具调用，`search_papers` 常被并排调用两次）
在给出任何回答之前就撞上 `tool_limit_exceeded`——正样本也一样，
负样本全进 error 分母，整份拒答指标没有任何分辨力。

护栏必须能配置且默认值要放过正常的多轮检索，这里锁住两件事：

1. 路由真的从 Settings 取值（用非默认值证明透传）；
2. 护栏本身被校验，非法值显式拒绝而不是静默失效。
"""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.agent.mock_llm import MockLLMAdapter
from app.api import agent as agent_api
from app.core.config import Settings


def test_agent_limits_come_from_settings(monkeypatch):
    """路由不得写死护栏值；写死的 5 曾让所有请求终止在工具上限。"""

    monkeypatch.setattr(
        agent_api,
        "get_settings",
        lambda: SimpleNamespace(
            AGENT_MAX_TOOL_CALLS=7,
            AGENT_MAX_LLM_CALLS=9,
            AGENT_MAX_TOTAL_TOKENS=12345,
        ),
    )

    agent = agent_api.get_research_agent(
        session_factory=object(),
        llm=MockLLMAdapter([]),
    )

    assert agent.executor.max_calls == 7
    assert agent.max_llm_calls == 9
    assert agent.max_total_tokens == 12345


@pytest.mark.parametrize(
    "field",
    ["AGENT_MAX_TOOL_CALLS", "AGENT_MAX_LLM_CALLS"],
)
@pytest.mark.parametrize("value", [0, -1])
def test_non_positive_agent_limits_rejected(field, value):
    """预算是硬约束，非法值必须显式拒绝而不是静默失效。"""

    with pytest.raises(ValidationError):
        Settings(
            DATABASE_URL="sqlite:///test.db",
            **{field: value},
            _env_file=None,
        )
