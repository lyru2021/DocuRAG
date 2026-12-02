"""P0-4 M3：失败分层诊断。

这些测试守的是「分类器的诚实性」，不是公式：

- **层级互斥且唯一**：一个样本只有一个 ``primary_failure_layer``，
  但 ``failure_reasons`` 可以有多条（高优先级失败不许掩盖已确认的次要问题）。
- **工程失败短路**：模型挂了之后检索/引用/回答根本没执行，
  不能把残留字段当成业务失败，也不能判成"检索没召回"。
- **检索判定只看证据**：依据是标准锚点 + 实际召回，绝不由"答案对不对"反推。
- **语义只认人工审核**：未审核 / 有争议 / 字段为 None 一律是 ``not_evaluated``，
  不默认成功也不默认失败。``none`` 与 ``not_evaluated`` 严格分开。
- **确定性**：输入顺序变化后，逐样本诊断与汇总字节一致；代表样本按稳定规则取，不随机。

纯函数，不连库、不调模型：
``pytest tests/test_agent_quality_diagnostics.py --noconftest -q``
"""

from __future__ import annotations

import json

import pytest

from app.evaluation.agent_quality.diagnostics import (
    FAILURE_LAYERS,
    PRIMARY_VALUES,
    CheckState,
    DiagnosticInput,
    HumanReview,
    StageExecution,
    diagnose,
    diagnose_all,
    summarize_diagnostics,
)
from app.evaluation.agent_quality.metrics import (
    CaseRun,
    CitationAuditRecord,
    EvidenceItem,
    VerificationRecord,
)
from app.evaluation.agent_quality.schema import QuestionCase, ReviewStatus

SECRET_MARKER = "SECRET_PAPER_TEXT_MARKER"
ANCHOR_TEXT = "log-mel spectrogram features"


def _case(**overrides) -> QuestionCase:
    payload = {
        "question_id": "c1-001",
        "category": "single_paper_fact",
        "endpoint": "query",
        "question": "What input representation is used?",
        "targets": [31],
        "expected_evidence": [
            {"document_id": 31, "anchor": ANCHOR_TEXT, "page": 2}
        ],
        "reference_answer_points": ["log-mel"],
        "expected_behavior": "answer",
    }
    payload.update(overrides)
    return QuestionCase.model_validate(payload)


def _abstain_case(**overrides) -> QuestionCase:
    return _case(
        expected_behavior="abstain",
        expected_evidence=[],
        reference_answer_points=[],
        **overrides,
    )


def _audit(total=1, supported=1, unsupported=0, page=0) -> CitationAuditRecord:
    return CitationAuditRecord(
        total_claims=total,
        supported=supported,
        unsupported=unsupported,
        page_mismatched=page,
        has_any_citation=total > 0,
    )


def _run(**overrides) -> CaseRun:
    payload = {
        "question_id": "c1-001",
        "category": "single_paper_fact",
        "expected_behavior": "answer",
        "status": "completed",
        "answer": f"The detector uses {SECRET_MARKER}.",
        "expected_chunk_ids": (11,),
        "evidence": (EvidenceItem(document_id=31, chunk_id=11, page_start=2, page_end=2),),
        "citation_audit": _audit(),
        "llm_calls": 2,
        "total_tokens": 800,
        "latency_ms": 1200.0,
    }
    payload.update(overrides)
    return CaseRun(**payload)


def _reviewed(**overrides) -> HumanReview:
    payload = {
        "case_id": "c1-001",
        "status": ReviewStatus.REVIEWED,
        "claim_support": True,
        "answer_completeness": True,
        "behavior_correct": True,
        "source_reference": "human_review.csv#row=1",
    }
    payload.update(overrides)
    return HumanReview(**payload)


def _input(**overrides) -> DiagnosticInput:
    payload = {"case": _case(), "run": _run(), "review": _reviewed()}
    payload.update(overrides)
    return DiagnosticInput(**payload)


def _stable(item: DiagnosticInput) -> str:
    return json.dumps(diagnose(item), ensure_ascii=False, sort_keys=True)


# ---------------------------------------------------------------------------
# 工程失败（最高优先级 + 不得把未执行阶段判成业务失败）
# ---------------------------------------------------------------------------


def test_pure_engineering_failure():
    result = diagnose(
        _input(
            run=_run(status="llm_timeout", error_type="timeout", answer=None)
        )
    )

    assert result["primary_failure_layer"] == "engineering"
    assert result["failure_reasons"] == ["engineering_failure"]
    assert result["layer_checks"]["retrieval"] == "not_executed"
    assert result["layer_checks"]["citation"] == "not_executed"
    assert result["layer_checks"]["semantic"] == "not_executed"
    assert result["evaluation_status"] == "evaluated"


def test_engineering_failure_with_visible_anomalies_is_not_a_business_failure():
    """残留的 unsupported 引用、非空答案只是"可见异常"，不是已执行的业务检查。"""

    result = diagnose(
        _input(
            run=_run(
                status="llm_rate_limited",
                error_type="rate_limit",
                citation_audit=_audit(total=4, supported=0, unsupported=4),
                evidence=(),
            )
        )
    )

    assert result["primary_failure_layer"] == "engineering"
    assert result["failure_reasons"] == ["engineering_failure"]
    assert not any(
        reason.startswith(("retrieval_", "citation_", "semantic_"))
        for reason in result["failure_reasons"]
    )
    assert "visible_citation_audit_unsupported" in result["observations"]
    assert "visible_answer_present" in result["observations"]


def test_engineering_short_circuits_even_when_stages_are_marked_executed():
    """调用方误标阶段也不改口径：工程失败之后的阶段一律视为未执行。"""

    result = diagnose(
        _input(
            run=_run(status="budget_exceeded"),
            stages=StageExecution(
                retrieval=CheckState.EXECUTED,
                citation=CheckState.EXECUTED,
                semantic=CheckState.EXECUTED,
            ),
        )
    )

    assert result["primary_failure_layer"] == "engineering"
    assert result["layer_checks"]["citation"] == "not_executed"


def test_planning_failed_is_also_engineering():
    """M2 把 planning_failed 归入工程失败，M3 必须沿用同一判定，不另立口径。"""

    result = diagnose(_input(run=_run(status="planning_failed")))

    assert result["primary_failure_layer"] == "engineering"


# ---------------------------------------------------------------------------
# 检索层
# ---------------------------------------------------------------------------


def test_retrieval_missed_standard_evidence():
    result = diagnose(_input(run=_run(evidence=())))

    assert result["primary_failure_layer"] == "retrieval"
    assert "retrieval_missed_anchor" in result["failure_reasons"]
    assert result["layer_checks"]["retrieval"] == "failed"
    # 检索判定不能由回答反推：答案文本没有出现在判据里。
    assert SECRET_MARKER not in json.dumps(result, ensure_ascii=False)


def test_retrieval_is_not_applicable_without_expected_evidence():
    """无答案题没有标准证据，不能因为"没召回"就算检索失败。"""

    result = diagnose(
        _input(
            case=_abstain_case(),
            run=_run(
                expected_behavior="abstain",
                expected_chunk_ids=(),
                evidence=(),
                auto_abstained=True,
                answer="I cannot answer this.",
                citation_audit=_audit(total=0, supported=0),
            ),
        )
    )

    assert result["layer_checks"]["retrieval"] == "not_applicable"
    assert "retrieval_missed_anchor" not in result["failure_reasons"]


def test_partially_resolved_anchors_are_not_evaluated_not_passed():
    """题面声明 2 条证据、只解析出 1 条 chunk 时，分母不完整，不能判通过。"""

    case = _case(
        expected_evidence=[
            {"document_id": 31, "anchor": ANCHOR_TEXT, "page": 2},
            {"document_id": 31, "anchor": "raw waveform comparison", "page": 3},
        ]
    )
    result = diagnose(
        _input(case=case, run=_run(expected_chunk_ids=(11,)))
    )

    assert result["layer_checks"]["retrieval"] == "not_evaluated"
    assert "retrieval_anchors_partially_resolved" in result["not_evaluated_reasons"]


# ---------------------------------------------------------------------------
# 引用层（四类区分）
# ---------------------------------------------------------------------------


def test_retrieval_ok_but_citation_wrong_source():
    result = diagnose(
        _input(run=_run(citation_audit=_audit(total=2, supported=0, unsupported=2)))
    )

    assert result["layer_checks"]["retrieval"] == "passed"
    assert result["primary_failure_layer"] == "citation"
    assert "citation_wrong_source" in result["failure_reasons"]


def test_citation_no_citation_when_conclusion_has_zero_claims():
    result = diagnose(
        _input(run=_run(citation_audit=_audit(total=0, supported=0)))
    )

    assert "citation_no_citation" in result["failure_reasons"]
    assert result["primary_failure_layer"] == "citation"


def test_abstention_with_zero_citations_is_not_a_citation_failure():
    """拒答本来就不需要引用，零 claim 不算"无引用"。"""

    result = diagnose(
        _input(
            case=_abstain_case(),
            run=_run(
                expected_behavior="abstain",
                auto_abstained=True,
                answer="Not supported by the documents.",
                citation_audit=_audit(total=0, supported=0),
            ),
        )
    )

    assert "citation_no_citation" not in result["failure_reasons"]


def test_citation_source_conflict_uses_off_target_documents():
    case = _case(targets=[31, 32], question="Compare document 31 and 32.")
    result = diagnose(
        _input(case=case, run=_run(), cited_document_ids=(31, 99))
    )

    assert "citation_source_conflict" in result["failure_reasons"]
    evidence = result["reason_evidence"]["citation_source_conflict"]
    assert any("99" in item and "targets" in item for item in evidence)


def test_citation_incomplete_when_cross_paper_cites_only_one_side():
    case = _case(targets=[31, 32], question="Compare document 31 and 32.")
    result = diagnose(
        _input(case=case, run=_run(), cited_document_ids=(31,))
    )

    assert "citation_incomplete" in result["failure_reasons"]


def test_citation_incomplete_when_quotes_cannot_be_verified():
    result = diagnose(
        _input(
            run=_run(
                verification=VerificationRecord(
                    quote_verified=1,
                    evidence_not_found=2,
                    quote_mismatch=1,
                )
            )
        )
    )

    assert "citation_incomplete" in result["failure_reasons"]


def test_citation_page_mismatch_is_wrong_source():
    result = diagnose(
        _input(run=_run(citation_audit=_audit(total=3, supported=2, page=1)))
    )

    assert "citation_wrong_source" in result["failure_reasons"]
    assert result["primary_failure_layer"] == "citation"


def test_citation_audit_missing_is_not_evaluated():
    result = diagnose(_input(run=_run(citation_audit=None)))

    assert result["layer_checks"]["citation"] == "not_evaluated"
    assert "citation_audit_missing" in result["not_evaluated_reasons"]


# ---------------------------------------------------------------------------
# 语义层（只认人工审核）
# ---------------------------------------------------------------------------


def test_human_semantic_failure_with_everything_else_passing():
    result = diagnose(_input(review=_reviewed(claim_support=False)))

    assert result["primary_failure_layer"] == "semantic"
    assert "semantic_unsupported_claim" in result["failure_reasons"]
    assert result["layer_checks"]["retrieval"] == "passed"
    assert result["layer_checks"]["citation"] == "passed"


def test_human_behavior_mismatch_is_semantic_failure():
    result = diagnose(_input(review=_reviewed(behavior_correct=False)))

    assert "semantic_wrong_behavior" in result["failure_reasons"]


def test_human_incomplete_answer_is_semantic_failure():
    result = diagnose(_input(review=_reviewed(answer_completeness=False)))

    assert "semantic_incomplete_answer" in result["failure_reasons"]


def test_missing_human_review_is_not_evaluated_not_none():
    result = diagnose(_input(review=None))

    assert result["primary_failure_layer"] == "not_evaluated"
    assert result["evaluation_status"] == "not_evaluated"
    assert "semantic_missing_review" in result["not_evaluated_reasons"]
    assert result["layer_checks"]["semantic"] == "not_evaluated"


def test_unreviewed_status_does_not_count_as_pass_or_fail():
    result = diagnose(_input(review=_reviewed(status=ReviewStatus.UNREVIEWED)))

    assert result["primary_failure_layer"] == "not_evaluated"
    assert "semantic_missing_review" in result["not_evaluated_reasons"]


def test_disputed_review_is_not_evaluated():
    result = diagnose(_input(review=_reviewed(status=ReviewStatus.DISPUTED)))

    assert result["primary_failure_layer"] == "not_evaluated"
    assert "semantic_disputed" in result["not_evaluated_reasons"]


def test_missing_semantic_field_is_not_evaluated():
    result = diagnose(_input(review=_reviewed(claim_support=None)))

    assert result["layer_checks"]["semantic"] == "not_evaluated"
    assert "semantic_missing_field:claim_support" in result["not_evaluated_reasons"]


def test_semantic_check_is_applicable_to_every_behavior():
    """abstain 题没有 claim，但"行为判对"仍必须人工确认。"""

    result = diagnose(
        _input(
            case=_abstain_case(),
            run=_run(
                expected_behavior="abstain",
                auto_abstained=True,
                answer="Not answerable.",
            ),
            review=_reviewed(behavior_correct=False),
        )
    )

    assert "semantic_wrong_behavior" in result["failure_reasons"]


# ---------------------------------------------------------------------------
# none / not_evaluated / 阶段未执行 / 字段为 None
# ---------------------------------------------------------------------------


def test_all_checks_pass_returns_none():
    result = diagnose(_input())

    assert result["primary_failure_layer"] == "none"
    assert result["evaluation_status"] == "evaluated"
    assert result["failure_reasons"] == []
    assert result["not_evaluated_reasons"] == []
    assert all(
        result["layer_checks"][layer] in {"passed", "not_applicable"}
        for layer in FAILURE_LAYERS
        if layer != "engineering"
    )


def test_none_and_not_evaluated_are_distinct():
    passed = diagnose(_input())
    unknown = diagnose(_input(review=None))

    assert passed["primary_failure_layer"] == "none"
    assert unknown["primary_failure_layer"] == "not_evaluated"
    assert "none" not in PRIMARY_VALUES[:4]


def test_stage_not_executed_is_recorded_and_blocks_none():
    result = diagnose(
        _input(stages=StageExecution(citation=CheckState.NOT_EXECUTED))
    )

    assert result["layer_checks"]["citation"] == "not_evaluated"
    assert "citation_not_executed" in result["not_evaluated_reasons"]
    assert result["primary_failure_layer"] == "not_evaluated"


def test_stage_not_applicable_is_not_a_failure():
    result = diagnose(
        _input(stages=StageExecution(citation=CheckState.NOT_APPLICABLE))
    )

    assert result["layer_checks"]["citation"] == "not_applicable"
    assert result["primary_failure_layer"] == "none"


def test_none_fields_do_not_crash_and_do_not_fake_success():
    """answer / status / citation_audit / evidence 全为 None 时也要给出可解释结果。"""

    run = CaseRun(
        question_id="c1-001",
        category="single_paper_fact",
        expected_behavior="answer",
        status=None,
        answer=None,
        expected_chunk_ids=(11,),
        evidence=(),
        citation_audit=None,
    )
    result = diagnose(_input(run=run, review=None))

    assert result["primary_failure_layer"] == "retrieval"
    assert result["evaluation_status"] == "partial"
    assert "citation_audit_missing" in result["not_evaluated_reasons"]
    assert "semantic_missing_review" in result["not_evaluated_reasons"]
    assert result["layer_checks"]["retrieval"] == "failed"


def test_primary_failure_layer_is_single_and_declared():
    result = diagnose(_input())

    assert isinstance(result["primary_failure_layer"], str)
    assert result["primary_failure_layer"] in PRIMARY_VALUES


# ---------------------------------------------------------------------------
# 多个失败原因 / 多同层样本 / 确定性
# ---------------------------------------------------------------------------


def test_multiple_failure_reasons_are_preserved_under_one_primary():
    result = diagnose(
        _input(
            run=_run(
                evidence=(),
                citation_audit=_audit(total=3, supported=0, unsupported=3),
            ),
            review=_reviewed(claim_support=False, behavior_correct=False),
        )
    )

    assert result["primary_failure_layer"] == "retrieval"
    assert set(result["layer_reasons"]["retrieval"]) == {"retrieval_missed_anchor"}
    assert "citation_wrong_source" in result["failure_reasons"]
    assert "semantic_unsupported_claim" in result["failure_reasons"]
    assert "semantic_wrong_behavior" in result["failure_reasons"]
    assert len(result["failure_reasons"]) == len(set(result["failure_reasons"]))
    assert result["failure_reasons"] == sorted(result["failure_reasons"])


def test_secondary_reasons_do_not_change_primary():
    result = diagnose(
        _input(
            run=_run(citation_audit=_audit(total=2, supported=0, unsupported=2)),
            review=_reviewed(behavior_correct=False),
        )
    )

    assert result["primary_failure_layer"] == "citation"


def test_multiple_samples_with_same_layer_are_aggregated():
    inputs = [
        DiagnosticInput(
            case=_case(question_id=f"c1-{index:03d}"),
            run=_run(question_id=f"c1-{index:03d}", status="llm_error"),
        )
        for index in range(1, 4)
    ]

    summary = summarize_diagnostics(diagnose_all(inputs))

    assert summary["counts_by_primary"]["engineering"] == 3
    assert summary["layers"]["engineering"]["sample_count"] == 3
    assert len(summary["layers"]["engineering"]["representative_samples"]) == 3


def test_diagnose_all_orders_by_case_id():
    inputs = [
        DiagnosticInput(case=_case(question_id="c1-003"), run=_run(question_id="c1-003")),
        DiagnosticInput(case=_case(question_id="c1-001"), run=_run(question_id="c1-001")),
        DiagnosticInput(case=_case(question_id="c1-002"), run=_run(question_id="c1-002")),
    ]

    assert [item["case_id"] for item in diagnose_all(inputs)] == [
        "c1-001",
        "c1-002",
        "c1-003",
    ]


def test_input_order_does_not_change_results():
    inputs = [
        DiagnosticInput(
            case=_case(question_id="c1-001"),
            run=_run(question_id="c1-001"),
        ),
        DiagnosticInput(
            case=_case(question_id="c1-002"),
            run=_run(question_id="c1-002", status="llm_timeout"),
        ),
        DiagnosticInput(
            case=_case(question_id="c1-003"),
            run=_run(question_id="c1-003", evidence=()),
        ),
        DiagnosticInput(
            case=_case(question_id="c1-004"),
            run=_run(question_id="c1-004"),
            review=None,
        ),
    ]

    forward = (diagnose_all(inputs), summarize_diagnostics(diagnose_all(inputs)))
    backward = (
        diagnose_all(list(reversed(inputs))),
        summarize_diagnostics(diagnose_all(list(reversed(inputs)))),
    )

    assert json.dumps(forward, ensure_ascii=False, sort_keys=True) == json.dumps(
        backward, ensure_ascii=False, sort_keys=True
    )


def test_same_input_repeated_is_byte_identical():
    item = _input()

    assert _stable(item) == _stable(item)


def test_summary_counts_cover_every_primary_value():
    summary = summarize_diagnostics(diagnose_all([_input()]))

    assert set(summary["counts_by_primary"]) == set(PRIMARY_VALUES)
    assert summary["n_cases"] == 1


# ---------------------------------------------------------------------------
# 代表样本：稳定规则、上限、可追溯、不泄露
# ---------------------------------------------------------------------------


def test_representative_samples_are_capped_and_stably_selected():
    inputs = [
        DiagnosticInput(
            case=_case(question_id=f"c1-{index:03d}"),
            run=_run(question_id=f"c1-{index:03d}", status="llm_error"),
        )
        for index in range(7, 0, -1)
    ]

    samples = summarize_diagnostics(diagnose_all(inputs))["layers"][
        "engineering"
    ]["representative_samples"]

    assert len(samples) == 5
    assert [item["case_id"] for item in samples] == [
        "c1-001",
        "c1-002",
        "c1-003",
        "c1-004",
        "c1-005",
    ]


def test_representative_sample_is_traceable_to_the_run():
    inputs = [
        DiagnosticInput(
            case=_case(question_id="c1-007"),
            run=_run(question_id="c1-007", evidence=()),
        )
    ]

    sample = summarize_diagnostics(diagnose_all(inputs))["layers"]["retrieval"][
        "representative_samples"
    ][0]

    assert sample["case_id"] == "c1-007"
    assert "retrieval_missed_anchor" in sample["failure_reason_codes"]
    assert sample["record_reference"] == "runs[]#case_id=c1-007"
    assert sample["audit_evidence"]


def test_semantic_representative_points_to_human_review_row():
    inputs = [
        DiagnosticInput(
            case=_case(question_id="c1-008"),
            run=_run(question_id="c1-008"),
            review=_reviewed(claim_support=False),
        )
    ]

    sample = summarize_diagnostics(diagnose_all(inputs))["layers"]["semantic"][
        "representative_samples"
    ][0]

    assert "human_review.csv#row=1" in sample["record_reference"]


def test_summary_distribution_counts_primary_layer_reasons():
    inputs = [
        DiagnosticInput(
            case=_case(question_id=f"c1-{index:03d}"),
            run=_run(question_id=f"c1-{index:03d}", evidence=()),
        )
        for index in range(1, 4)
    ]

    layer = summarize_diagnostics(diagnose_all(inputs))["layers"]["retrieval"]

    assert layer["primary_reason_distribution"] == {"retrieval_missed_anchor": 3}
    assert "selection_rule" in layer


def test_summary_never_leaks_answer_or_paper_text():
    inputs = [
        _input(),
        DiagnosticInput(
            case=_case(question_id="c1-002"),
            run=_run(question_id="c1-002", evidence=()),
        ),
    ]

    rendered = json.dumps(
        summarize_diagnostics(diagnose_all(inputs)), ensure_ascii=False
    )

    assert SECRET_MARKER not in rendered
    assert ANCHOR_TEXT not in rendered
    assert "reasoning" not in rendered.lower()
