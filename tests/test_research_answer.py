"""验证科研 Graph 最终回答与核验后的证据矩阵一致。"""

from copy import deepcopy
import json

import pytest

from app.agent.evidence_matrix import RESEARCH_FIELDS
from app.agent.fact_extractor import FactExtractor
from app.agent.llm_adapter import LLMResponse
from app.agent.mock_llm import MockLLMAdapter
from app.agent.research_final_matrix import final_matrix_node
from app.agent.research_graph import (
    answer_node, build_research_graph, initial_research_state, matrix_node, plan_node,
)
from app.agent.tool_executor import ToolExecutor
from app.agent.tool_registry import RegisteredTool, ToolRegistry
from app.agent.tool_schemas import SearchChunksArgs


QUESTION = "Compare document 31 and document 32 methods"
FIELD_TEXT = {
    "method": "The method uses a transformer.",
    "experimental_conditions": "The dataset has 20 samples.",
    "conclusion": "The measured score is 0.8.",
}


def make_evidence(document_id):
    """构造不依赖数据库或外部模型的合成原文。"""
    return {
        "document_id": document_id, "chunk_id": document_id * 100,
        "title": f"Paper {document_id}", "page_start": 2, "page_end": 2,
        "content": " ".join(FIELD_TEXT.values()),
    }


def make_fact(document_id, field):
    """每个陈述都附带其实际来源及精确原文。"""
    return {
        "document_id": document_id, "chunk_id": document_id * 100,
        "field": field, "claim": FIELD_TEXT[field], "quote": FIELD_TEXT[field],
        "page_start": 2, "page_end": 2,
    }


def make_state(fields=()):
    """通过现有规划、矩阵和最终核验节点生成待回答状态。"""
    state = initial_research_state(QUESTION)
    state.update(plan_node(state))
    state["evidence"] = [make_evidence(doc) for doc in (31, 32)]
    state["fact_verifications"] = [
        {"status": "quote_verified", "fact": make_fact(doc, field)}
        for doc in (31, 32) for field in fields
    ]
    state.update(matrix_node(state))
    state.update(final_matrix_node(state))
    return state


def test_answer_without_evidence_preserves_safe_legacy_result():
    """空矩阵和只有空论文行都不能生成结论。"""
    state = initial_research_state(QUESTION)
    for matrix in ([], make_state()["evidence_matrix"]):
        state["evidence_matrix"] = matrix
        result = answer_node(state)
        assert result["status"] == "insufficient_evidence"
        assert result["answer"] == "未找到充分证据"


def test_partial_verified_fields_are_reported_with_sources():
    """部分核验事实必须出现在回答中，缺失字段仍标记不足。"""
    state = make_state(["method"])
    result = answer_node(state)
    assert result["status"] == "partial_evidence"
    assert FIELD_TEXT["method"] in result["answer"]
    assert "Document 31, Chunk 3100, p.2" in result["answer"]
    assert "Document 32, Chunk 3200, p.2" in result["answer"]
    assert "证据不足：暂无经过原文匹配的字段事实。" in result["answer"]
    assert "引用已核验，陈述待审核" in result["answer"]


def test_full_quote_coverage_never_claims_semantic_support():
    """所有字段有引文时不能无条件拒答，也不能升级为语义正确。"""
    state = make_state(RESEARCH_FIELDS)
    # 故意放置过时的中间判断：最终判断必须依据实际矩阵。
    state["evidence_judgement"] = {"sufficient_quote_coverage": False}
    result = answer_node(state)
    assert result["status"] == "quote_verified"
    assert result["evidence_judgement"]["sufficient_quote_coverage"] is True
    assert "未找到充分证据" not in result["answer"]
    assert "证据不足：暂无经过原文匹配的字段事实。" not in result["answer"]
    assert "尚未完成独立语义审核" in result["answer"]
    assert "不自动生成跨论文性能优劣或因果性结论" in result["answer"]
    for row in result["evidence_matrix"]:
        assert len(row["quote_verified_facts"]) == 3
        assert all(row[field]["status"] != "supported" for field in RESEARCH_FIELDS)


def test_candidates_survive_failed_extraction_without_becoming_verified_claims():
    """事实提取失败后仍报告候选来源，但不能编造已核验陈述。"""
    state = make_state()
    state["steps"].append({"step": "extract_facts", "status": "failed", "detail": "TimeoutError"})
    original = deepcopy(state)
    result = answer_node(state)
    assert result["status"] == "partial_evidence"
    assert "候选原文" in result["answer"]
    assert "尚无通过引文核验" in result["answer"]
    assert "部分步骤执行失败" in result["answer"]
    assert "**模型陈述：**" not in result["answer"]
    assert state == original


def test_failed_supplement_keeps_previously_verified_facts():
    """补检提取失败不得导致初检有效事实被整体拒绝。"""
    state = make_state(["method"])
    state["steps"].append({
        "step": "supplementary_facts", "status": "failed", "detail": "RuntimeError",
    })
    result = answer_node(state)
    assert result["status"] == "partial_evidence"
    assert FIELD_TEXT["method"] in result["answer"]
    assert result["steps"][-2]["status"] == "failed"
    assert "部分步骤执行失败" in result["answer"]


def test_final_matrix_rejection_is_not_overridden_by_stale_judgement():
    """上游虚假 verified 状态及覆盖标志不能绕过最终矩阵的过滤。"""
    state = make_state(["method"])
    state["fact_verifications"][0]["fact"]["quote"] = "Fabricated perfect accuracy."
    state["fact_verifications"][0]["fact"]["claim"] = "Fabricated claim."
    state.update(final_matrix_node(state))
    state["evidence_judgement"] = {"sufficient_quote_coverage": True}
    result = answer_node(state)
    assert result["status"] == "partial_evidence"
    assert "Fabricated" not in result["answer"]
    assert result["evidence_judgement"]["sufficient_quote_coverage"] is False
    assert FIELD_TEXT["method"] in result["answer"]


@pytest.mark.parametrize("change", [
    {"content": "Inconsistent replacement text."}, {"page_start": 9, "page_end": 9},
])
def test_conflicting_source_records_do_not_become_verified_answer(change):
    """同一 Chunk 的正文或页码冲突时，不任意挑一条当成真实来源。"""
    state = make_state(RESEARCH_FIELDS)
    state["evidence"].append({**state["evidence"][0], **change})
    result = answer_node(state)
    assert result["status"] == "partial_evidence"
    assert "来源记录冲突" in result["answer"]
    assert "Document 31, Chunk 3100" not in result["answer"]
    assert "Document 32, Chunk 3200" in result["answer"]
    assert result["evidence_matrix"][0]["quote_verified_facts"] == []
    assert result["evidence_judgement"]["sufficient_quote_coverage"] is False


def test_identical_duplicate_sources_do_not_remove_valid_quotes():
    """相同记录重复不代表来源冲突。"""
    state = make_state(RESEARCH_FIELDS)
    state["evidence"].append(dict(state["evidence"][0]))
    result = answer_node(state)
    assert result["status"] == "quote_verified"
    assert "来源记录冲突" not in result["answer"]


def test_answer_does_not_promote_facts_absent_from_final_matrix():
    """最终矩阵已经排除的事实不能从中间状态偷偷返回回答。"""
    state = make_state(RESEARCH_FIELDS)
    for row in state["evidence_matrix"]:
        row["quote_verified_facts"] = []
    result = answer_node(state)
    assert result["status"] == "partial_evidence"
    assert "**模型陈述：**" not in result["answer"]


def test_full_fields_in_one_paper_cannot_cover_a_missing_paper():
    """不能只统计成功论文而遗漏比较对象。"""
    state = make_state(RESEARCH_FIELDS)
    state["evidence"] = state["evidence"][:1]
    result = answer_node(state)
    assert result["status"] == "partial_evidence"
    assert result["evidence_matrix"][1]["quote_verified_facts"] == []
    assert result["evidence_judgement"]["missing_fields"]["32"] == list(RESEARCH_FIELDS)


def test_opposing_claims_with_real_quotes_remain_pending_semantic_review():
    """不同来源的相反陈述只能并列展示，不能擅自判定哪项结论真实。"""
    state = make_state(["method"])
    second = {**make_evidence(31), "chunk_id": 3101,
              "content": "The method does not use a transformer."}
    state["evidence"].append(second)
    fact = {**make_fact(31, "method"), "chunk_id": 3101,
            "claim": second["content"], "quote": second["content"]}
    state["fact_verifications"].append({"status": "quote_verified", "fact": fact})
    state.update(final_matrix_node(state))
    result = answer_node(state)
    assert FIELD_TEXT["method"] in result["answer"]
    assert second["content"] in result["answer"]
    assert "Document 31, Chunk 3101, p.2" in result["answer"]
    assert "陈述待审核" in result["answer"]
    assert all(row["method"]["status"] != "supported" for row in result["evidence_matrix"])


def test_graph_keeps_initial_quotes_when_supplementary_extraction_fails():
    """端到端执行补检失败分支，初检引文仍进入最终回答。"""
    from tests.test_research_recheck_integration import make_executor, make_response

    fact = {
        **make_fact(31, "method"), "chunk_id": 3101,
        "page_start": 1, "page_end": 1,
        "claim": "This paper investigates detection.",
        "quote": "This paper investigates detection.",
    }
    llm = MockLLMAdapter([
        make_response([fact]),
        LLMResponse(response_type="final_answer", content="invalid JSON",
                    provider="mock", model="test-model"),
    ])
    graph = build_research_graph(
        executor=make_executor(), fact_extractor=FactExtractor(llm),
    )
    result = graph.invoke(initial_research_state(
        "Compare document 31 and document 32 for deepfake detection",
    ))
    assert result["status"] == "partial_evidence"
    assert "Document 31, Chunk 3101, p.1" in result["answer"]
    assert fact["quote"] in result["answer"]
    assert any(step["step"] == "supplementary_facts" and step["status"] == "failed"
               for step in result["steps"])
    assert "部分步骤执行失败" in result["answer"]
    assert len(llm.calls) == 2


@pytest.mark.parametrize("fields,expected_status", [
    (("method",), "partial_evidence"), (RESEARCH_FIELDS, "quote_verified"),
])
def test_real_graph_answers_from_final_matrix_without_extra_llm_calls(fields, expected_status):
    """真实 Graph 节点链只用原有一次提取，回答直接渲染最终矩阵。"""
    facts = [make_fact(doc, field) for doc in (31, 32) for field in fields]
    llm = MockLLMAdapter([LLMResponse(
        response_type="final_answer", content=json.dumps({"facts": facts}),
        provider="mock", model="test-model",
    )])
    registry = ToolRegistry()
    registry.register(RegisteredTool(
        name="search_chunks", description="Search synthetic evidence",
        args_model=SearchChunksArgs,
        handler=lambda args: [make_evidence(args.document_id)],
    ))
    graph = build_research_graph(
        executor=ToolExecutor(registry), fact_extractor=FactExtractor(llm),
        enable_supplement=False,
    )
    result = graph.invoke(initial_research_state(QUESTION))
    assert result["status"] == expected_status
    assert len(llm.calls) == 1
    assert result["tool_calls"] == 2
    assert result["steps"][-2]["step"] == "final_matrix"
    assert result["steps"][-1]["step"] == "answer"
    assert "Document 31, Chunk 3100, p.2" in result["answer"]
