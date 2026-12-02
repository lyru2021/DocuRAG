"""P0-4 M2：四层指标纯函数。

这些测试守四件事，任何一件失守都会让报告数字变成"看起来精确的错数"：

1. **公式与分母**——检索召回按锚点算，引用有效率按 claim 算，
   两者不能互相冒充（``citation_validity`` 不是"答案准确率"）。
2. **工程失败不入业务分母**——模型超时既不是检索没召回，也不是引文不支持，
   混进分母会让"检索质量"随机器负载波动。
3. **空样本是 null 而不是 0.0**——0.0 会被读成"一条都没对"，null 才是"没有样本"。
4. **小样本抑制**——n < 10 只报计数，避免 1/1=100% 这种数字进报告。

纯函数，不连库、不调模型，可在隔离环境单独跑：
``pytest tests/test_agent_quality_metrics.py --noconftest -q``
"""

from __future__ import annotations

import pytest

from app.evaluation.agent_quality.metrics import (
    MIN_REPORTABLE_N,
    CaseRun,
    CitationAuditRecord,
    EvidenceItem,
    ToolCall,
    VerificationRecord,
    aggregate_metrics,
    answer_completeness,
    auto_behavior_correct,
    citation_validity,
    evidence_hit,
    evidence_recall,
    is_engineering_failure,
    percentile,
    quote_verified_rate,
    retrieval_latency_ms,
    tool_success_rate,
    unsupported_answer,
)


def _run(**overrides) -> CaseRun:
    payload = {
        "question_id": "c1-001",
        "category": "single_paper_fact",
        "expected_behavior": "answer",
        "status": "completed",
        "answer": "The detector uses log-mel features.",
    }
    payload.update(overrides)
    return CaseRun(**payload)


def _audit(total: int, supported: int, unsupported: int = 0, page: int = 0):
    return CitationAuditRecord(
        total_claims=total,
        supported=supported,
        unsupported=unsupported,
        page_mismatched=page,
        has_any_citation=total > 0,
    )


# ---------------------------------------------------------------------------
# 工程失败判定
# ---------------------------------------------------------------------------


def test_is_engineering_failure_recognizes_declared_statuses():
    assert is_engineering_failure("llm_timeout")
    assert is_engineering_failure("budget_exceeded")
    assert is_engineering_failure("planning_failed")


def test_is_engineering_failure_recognizes_new_llm_statuses_by_prefix():
    """新增 ``llm_*`` 状态时应自动归入工程失败，不用回来改集合。"""

    assert is_engineering_failure("llm_context_overflow")


def test_business_statuses_are_not_engineering_failures():
    for status in ("completed", "partial_evidence", "insufficient_evidence", None):
        assert not is_engineering_failure(status)


# ---------------------------------------------------------------------------
# 检索层
# ---------------------------------------------------------------------------


def test_evidence_recall_counts_hit_anchors_over_expected():
    run = _run(
        expected_chunk_ids=(11, 12, 13),
        evidence=(
            EvidenceItem(document_id=31, chunk_id=11, page_start=1, page_end=1),
            EvidenceItem(document_id=31, chunk_id=13, page_start=2, page_end=2),
        ),
    )

    assert evidence_recall(run) == pytest.approx(2 / 3)


def test_evidence_recall_is_none_when_question_has_no_anchor():
    """无答案题没有预期证据，不能按 0 分计入检索均值。"""

    assert evidence_recall(_run(expected_chunk_ids=())) is None


def test_evidence_hit_requires_every_anchor():
    partial = _run(
        expected_chunk_ids=(11, 12),
        evidence=(EvidenceItem(document_id=31, chunk_id=11),),
    )
    full = _run(
        expected_chunk_ids=(11, 12),
        evidence=(
            EvidenceItem(document_id=31, chunk_id=11),
            EvidenceItem(document_id=31, chunk_id=12),
        ),
    )

    assert evidence_hit(partial) == 0
    assert evidence_hit(full) == 1
    assert evidence_hit(_run(expected_chunk_ids=())) is None


def test_retrieval_latency_sums_only_retrieval_tools():
    run = _run(
        tool_calls=(
            ToolCall(name="search_chunks", status="success", elapsed_ms=120.0),
            ToolCall(name="get_evidence", status="success", elapsed_ms=30.5),
            ToolCall(name="search_papers", status="success", elapsed_ms=9.5),
            # 规划类工具不计入检索延迟，否则会把 LLM 耗时算成检索耗时。
            ToolCall(name="compare_papers", status="success", elapsed_ms=900.0),
        )
    )

    assert retrieval_latency_ms(run) == pytest.approx(160.0)


def test_retrieval_latency_ignores_failed_tools():
    run = _run(
        tool_calls=(
            ToolCall(name="search_chunks", status="success", elapsed_ms=100.0),
            ToolCall(name="search_chunks", status="error", elapsed_ms=500.0),
        )
    )

    assert retrieval_latency_ms(run) == pytest.approx(100.0)


def test_retrieval_latency_is_none_without_retrieval_calls():
    assert retrieval_latency_ms(_run()) is None


# ---------------------------------------------------------------------------
# 引用层
# ---------------------------------------------------------------------------


def test_citation_validity_is_supported_over_total_claims():
    run = _run(citation_audit=_audit(total=10, supported=7, unsupported=3))

    assert citation_validity(run) == pytest.approx(0.7)


def test_citation_validity_is_none_without_claims():
    """没有引用不等于引用全错；0/0 必须是 null。"""

    assert citation_validity(_run(citation_audit=_audit(total=0, supported=0))) is None
    assert citation_validity(_run(citation_audit=None)) is None


def test_quote_verified_rate_uses_all_verification_buckets():
    run = _run(
        verification=VerificationRecord(
            quote_verified=6,
            page_mismatch=3,
            quote_mismatch=1,
            evidence_not_found=0,
        )
    )

    assert quote_verified_rate(run) == pytest.approx(0.6)


def test_quote_verified_rate_is_none_when_nothing_proposed():
    assert quote_verified_rate(_run(verification=None)) is None
    assert quote_verified_rate(_run(verification=VerificationRecord())) is None


# ---------------------------------------------------------------------------
# 回答层（自动部分）
# ---------------------------------------------------------------------------


def test_answer_completeness_matches_terms_and_numbers():
    run = _run(
        answer="Their EER reached 4.2% on the SingFake benchmark.",
        reference_answer_points=("EER", "4.2%"),
    )

    assert answer_completeness(run) == pytest.approx(1.0)


def test_answer_completeness_requires_all_key_terms_of_a_point():
    run = _run(
        answer="The model uses log-mel features.",
        reference_answer_points=("log-mel and raw waveform",),
    )

    # 只出现 log-mel，没有 raw waveform —— 这条要点算未覆盖。
    assert answer_completeness(run) == pytest.approx(0.0)


def test_answer_completeness_does_not_match_number_prefix():
    """要点 4.2 不能被 4.25 命中，否则数字类要点全部虚高。"""

    run = _run(answer="The score was 4.25.", reference_answer_points=("4.2",))

    assert answer_completeness(run) == pytest.approx(0.0)


def test_answer_completeness_is_none_without_reference_points():
    assert answer_completeness(_run(reference_answer_points=())) is None


def test_answer_completeness_is_zero_when_answer_missing():
    """审核未通过要点、回答却是空的——这是不达标，不是"不适用"。"""

    run = _run(answer=None, reference_answer_points=("EER",))

    assert answer_completeness(run) == pytest.approx(0.0)


def test_auto_behavior_correct_scores_answer_and_abstain():
    assert auto_behavior_correct(_run(expected_behavior="answer")) == 1
    assert (
        auto_behavior_correct(_run(expected_behavior="answer", auto_abstained=True)) == 0
    )
    assert (
        auto_behavior_correct(_run(expected_behavior="abstain", auto_abstained=True)) == 1
    )
    assert auto_behavior_correct(_run(expected_behavior="abstain")) == 0


def test_auto_behavior_correct_leaves_partial_and_conflict_to_human():
    """这两类靠关键词判不了对错，自动列必须是 null，不能猜到 1/0。"""

    for behavior in ("partial_answer_with_correction", "surface_conflict"):
        assert auto_behavior_correct(_run(expected_behavior=behavior)) is None


def test_auto_behavior_correct_skips_engineering_failures():
    assert (
        auto_behavior_correct(
            _run(status="llm_timeout", error_type="timeout", auto_abstained=False)
        )
        is None
    )


def test_unsupported_answer_flags_conclusion_without_citations():
    """有结论、零引用——比引用错更糟，必须计入无依据回答。"""

    run = _run(citation_audit=_audit(total=0, supported=0))

    assert unsupported_answer(run) == 1


def test_unsupported_answer_flags_partially_supported_conclusion():
    run = _run(citation_audit=_audit(total=4, supported=3, unsupported=1))

    assert unsupported_answer(run) == 1


def test_unsupported_answer_is_none_for_abstentions():
    run = _run(
        auto_abstained=True,
        answer="I cannot answer from these documents.",
        citation_audit=_audit(total=0, supported=0),
    )

    assert unsupported_answer(run) is None


def test_tool_success_rate_ignores_non_tool_failures():
    run = _run(
        tool_calls=(
            ToolCall(name="search_chunks", status="success"),
            ToolCall(name="search_chunks", status="error", error_type="timeout"),
            ToolCall(name="get_evidence", status="success"),
        )
    )

    assert tool_success_rate(run) == pytest.approx(2 / 3)


def test_tool_success_rate_is_none_without_tool_calls():
    assert tool_success_rate(_run()) is None


# ---------------------------------------------------------------------------
# P95（nearest-rank，不插值）
# ---------------------------------------------------------------------------


def test_percentile_uses_nearest_rank():
    values = list(range(1, 11))

    assert percentile(values, 50) == 5
    assert percentile(values, 95) == 10


def test_percentile_keeps_tail_value_instead_of_interpolating():
    """插值会把 95 分位压成 9.55，掩盖真正的慢请求。"""

    assert percentile([1, 1, 1, 1, 1, 1, 1, 1, 1, 30], 95) == 30


def test_percentile_of_single_value_is_that_value():
    assert percentile([12.5], 95) == 12.5


def test_percentile_of_empty_sequence_is_none():
    assert percentile([], 95) is None


def test_percentile_rejects_out_of_range_q():
    with pytest.raises(ValueError):
        percentile([1.0], 0)


# ---------------------------------------------------------------------------
# 聚合
# ---------------------------------------------------------------------------


def test_aggregate_metrics_on_empty_runs_returns_nulls_not_zeros():
    metrics = aggregate_metrics([])

    assert metrics["n_runs"] == 0
    assert metrics["retrieval"]["evidence_recall_macro"] is None
    assert metrics["citation"]["citation_validity"]["rate"] is None
    assert metrics["answer_auto"]["behavior_accuracy_auto"]["rate"] is None
    assert metrics["engineering"]["latency_p50_ms"] is None


def test_aggregate_retrieval_reports_macro_and_micro_separately():
    runs = [
        _run(
            question_id="q1",
            expected_chunk_ids=(1, 2, 3),
            evidence=(EvidenceItem(document_id=1, chunk_id=1),),
        ),
        _run(
            question_id="q2",
            expected_chunk_ids=(4, 5),
            evidence=(
                EvidenceItem(document_id=1, chunk_id=4),
                EvidenceItem(document_id=1, chunk_id=5),
            ),
        ),
    ]

    retrieval = aggregate_metrics(runs)["retrieval"]

    # 宏平均：两道题等权 → (1/3 + 1) / 2
    assert retrieval["evidence_recall_macro"] == pytest.approx(2 / 3)
    # 微平均：命中锚点 3 / 预期锚点 5
    assert retrieval["evidence_recall_micro"] == pytest.approx(3 / 5)
    assert retrieval["anchors_expected"] == 5
    assert retrieval["questions_with_anchors"] == 2


def test_aggregate_excludes_engineering_failures_from_business_denominator():
    runs = [
        _run(question_id="q1", expected_behavior="answer", auto_abstained=False),
        _run(
            question_id="q2",
            expected_behavior="answer",
            status="llm_timeout",
            error_type="timeout",
            auto_abstained=True,
        ),
    ]

    metrics = aggregate_metrics(runs)

    assert metrics["n_runs"] == 2
    assert metrics["engineering"]["n_evaluable"] == 1
    assert metrics["engineering"]["n_engineering_failure"] == 1
    # 若把超时算成"误拒"，误拒率会变成 1/2；正确分母只有 1 道可评估题。
    assert metrics["answer_auto"]["false_abstention_rate"]["denominator"] == 1
    assert metrics["answer_auto"]["false_abstention_rate"]["rate"] == pytest.approx(0.0)


def test_aggregate_suppresses_rates_below_minimum_sample():
    runs = [
        _run(question_id=f"q{index}", auto_abstained=False)
        for index in range(MIN_REPORTABLE_N - 1)
    ]

    rate = aggregate_metrics(runs)["answer_auto"]["abstention_rate_on_unanswerable"]

    # 期望拒答的题数为 0 —— 分母为空，报 null。
    assert rate["rate"] is None

    answer_rate = aggregate_metrics(runs)["answer_auto"]["false_abstention_rate"]
    assert answer_rate["denominator"] == MIN_REPORTABLE_N - 1
    assert answer_rate["reportable"] is False

    enough = runs + [_run(question_id="q-last", auto_abstained=False)]
    assert (
        aggregate_metrics(enough)["answer_auto"]["false_abstention_rate"]["reportable"]
        is True
    )


def test_aggregate_counts_abstention_correctly_on_unanswerable_questions():
    runs = [
        _run(question_id="q1", expected_behavior="abstain", auto_abstained=True),
        _run(question_id="q2", expected_behavior="abstain", auto_abstained=False),
    ]

    rate = aggregate_metrics(runs)["answer_auto"]["abstention_rate_on_unanswerable"]

    assert rate["numerator"] == 1
    assert rate["denominator"] == 2
    assert rate["rate"] == pytest.approx(0.5)


def test_aggregate_citation_sums_claims_not_questions():
    runs = [
        _run(question_id="q1", citation_audit=_audit(total=4, supported=4)),
        _run(
            question_id="q2",
            citation_audit=_audit(total=6, supported=3, unsupported=3),
        ),
    ]

    citation = aggregate_metrics(runs)["citation"]

    assert citation["total_claims"] == 10
    assert citation["citation_validity"]["numerator"] == 7
    assert citation["citation_validity"]["rate"] == pytest.approx(0.7)


def test_aggregate_answer_completeness_averages_only_cases_with_points():
    runs = [
        _run(question_id="q1", answer="EER", reference_answer_points=("EER",)),
        _run(question_id="q2", answer="nothing", reference_answer_points=("EER",)),
        _run(question_id="q3", reference_answer_points=()),
    ]

    completeness = aggregate_metrics(runs)["answer_auto"]["answer_completeness"]

    assert completeness["numerator"] == 1
    assert completeness["denominator"] == 2
    assert completeness["rate"] == pytest.approx(0.5)


def test_aggregate_engineering_reports_failure_distribution_and_latency():
    runs = [
        _run(
            question_id="q1",
            tool_calls=(ToolCall(name="search_chunks", status="success"),),
            llm_calls=3,
            total_tokens=1200,
            latency_ms=1000.0,
        ),
        _run(
            question_id="q2",
            status="llm_rate_limited",
            error_type="rate_limit",
            latency_ms=3000.0,
        ),
    ]

    engineering = aggregate_metrics(runs)["engineering"]

    assert engineering["tool_calls_total"] == 1
    assert engineering["llm_calls_total"] == 3
    assert engineering["total_tokens"] == 1200
    assert engineering["latency_p95_ms"] == pytest.approx(3000.0)
    assert engineering["status_counts"] == {"completed": 1, "llm_rate_limited": 1}
    assert engineering["error_type_counts"] == {"rate_limit": 1}


def test_aggregate_keeps_claim_support_rate_null_for_human_review():
    """语义支持率必须由人工标注，自动列永远是 null。"""

    runs = [_run(citation_audit=_audit(total=2, supported=2))]

    assert aggregate_metrics(runs)["answer_auto"]["claim_support_rate"] is None
