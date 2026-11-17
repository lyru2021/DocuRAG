"""验证规划失败时 Graph 返回结构化失败，而不是抛出异常。

背景：`choose_retrieval_query()` 曾抛出裸 `ValueError`，而 `plan_node` 只捕获
`ResearchPlanningError`，未识别意图的问题会让整个 `graph.invoke()` 抛出。
本文件的用例锁死修复后的行为。
"""

from app.agent.research_graph import (
    build_research_graph,
    initial_research_state,
)

UNKNOWN_INTENT_QUESTION = (
    "Compare document 31 and document 32 "
    "on their ablation studies"
)

SINGLE_DOCUMENT_QUESTION = (
    "Compare deepfake detection in document 31"
)

VALID_QUESTION = (
    "Compare the detection methods used "
    "in document 31 and document 32."
)


def test_unknown_intent_returns_planning_failed():
    """意图不在白名单内时，Graph 必须返回失败状态而不是抛出。"""

    result = build_research_graph().invoke(
        initial_research_state(UNKNOWN_INTENT_QUESTION)
    )

    assert result["status"] == "planning_failed"

    # 回答必须说明“没有检索”，不能伪装成“库中没有证据”。
    assert result["answer"]
    assert "没有执行任何检索" in result["answer"]
    assert "至少两篇论文的 ID" in result["answer"]

    assert any(
        step["step"] == "plan" and step["status"] == "failed"
        for step in result["steps"]
    )


def test_planning_failure_is_not_reported_as_insufficient_evidence():
    """规划失败不能被 answer 节点覆盖成 insufficient_evidence。

    两者对调用方的含义完全不同：前者是“问题需要改写”，
    后者是“检索过了但没有证据”。
    """

    result = build_research_graph().invoke(
        initial_research_state(UNKNOWN_INTENT_QUESTION)
    )

    assert result["status"] != "insufficient_evidence"
    assert result["status"] == "planning_failed"

    # 规划失败时不该执行检索，也不该追加回答步骤的成功记录。
    assert not any(
        step["step"] == "retrieve" for step in result["steps"]
    )
    assert any(
        step["step"] == "answer" and step["status"] == "skipped"
        for step in result["steps"]
    )


def test_single_document_question_returns_planning_failed():
    """只有一个论文 ID 时不能声称完成跨论文比较。"""

    result = build_research_graph().invoke(
        initial_research_state(SINGLE_DOCUMENT_QUESTION)
    )

    assert result["status"] == "planning_failed"
    assert result["answer"]
    assert "至少两篇论文的 ID" in result["answer"]


def test_valid_question_still_reaches_answer_node():
    """回归：修复不能把正常问题也判成规划失败。"""

    result = build_research_graph().invoke(
        initial_research_state(VALID_QUESTION)
    )

    assert result["status"] != "planning_failed"

    assert any(
        step["step"] == "plan" and step["status"] == "success"
        for step in result["steps"]
    )

    assert any(
        step["step"] == "answer" and step["status"] == "success"
        for step in result["steps"]
    )
