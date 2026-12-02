"""P0-4 M5：派生报告构建与 Markdown 渲染。

这些测试守的是「报告诚实性」——M2 的口径在报告层不得走样：

- n < 10 → 不报百分比（reportable=False / Markdown 只给计数）；
- 0/0 → n/a，不写 0.0；
- P95 用 nearest-rank（尾延迟是真实观测值）；
- 工程失败不进业务指标分母；
- 字符串完整性弱代理与人工语义正确率分表，自动列不冒充人工；
- 未审核 / 不可判定 / 不适用单列，不塞进"通过"；
- JSON 与 Markdown 字段一致：同一份报告两种载体核心数字相同。

纯函数，不连库、不调模型：
``python -m pytest tests/test_agent_quality_report.py --noconftest -q``
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from app.evaluation.agent_quality.harness import (
    SNAPSHOT_VERSION,
    run_real_evaluation,
)
from app.evaluation.agent_quality.report import (
    REPORT_GENERATOR_VERSION,
    build_derived_report,
    render_markdown,
    write_report,
)
from app.evaluation.agent_quality.schema import AgentQualityDataset, QuestionCase


def _case(question_id: str, **overrides) -> QuestionCase:
    payload = {
        "question_id": question_id,
        "category": "single_paper_fact",
        "endpoint": "query",
        "question": f"What does document {{first}} use in {question_id}?",
        "targets": [31],
        "reference_answer_points": ["log-mel"],
        "expected_evidence": [
            {"document_id": 31, "anchor": "log-mel spectrogram features", "page": 2}
        ],
        "expected_behavior": "answer",
    }
    payload.update(overrides)
    return QuestionCase.model_validate(payload)


def _dataset() -> AgentQualityDataset:
    return AgentQualityDataset.model_validate(
        {
            "version": "v2-test",
            "cases": [_case("c1-001"), _case("c1-002"), _case("c1-003")],
        }
    )


def _record(question_id: str, **overrides) -> dict:
    payload = {
        "question_id": question_id,
        "category": "single_paper_fact",
        "expected_behavior": "answer",
        "status": "completed",
        "error_type": None,
        "answer": "The detector uses log-mel spectrogram features.",
        "expected_chunk_ids": [11],
        "evidence": [
            {"document_id": 31, "chunk_id": 11, "page_start": 2, "page_end": 2}
        ],
        "citation_audit": {
            "total_claims": 1,
            "supported": 1,
            "unsupported": 0,
            "page_mismatched": 0,
            "has_any_citation": True,
        },
        "verification": None,
        "tool_calls": [{"name": "search_chunks", "status": "success", "elapsed_ms": 30.0}],
        "llm_calls": 2,
        "input_tokens": 500,
        "output_tokens": 300,
        "total_tokens": 800,
        "latency_ms": 1200.0,
        "auto_abstained": False,
        "reference_answer_points": ["log-mel"],
        "http_status": 200,
        "cited_document_ids": [31],
    }
    payload.update(overrides)
    return payload


def _snapshot_with(records: list[dict], **overrides) -> dict:
    from app.evaluation.agent_quality.dataset import dataset_sha256

    snapshot = {
        "snapshot_version": SNAPSHOT_VERSION,
        "kind": "execution_snapshot",
        "evaluation_run_id": "aq-report-test",
        "mode": "real",
        "dataset_version": "v2-test",
        "dataset_sha256": dataset_sha256(_dataset()),
        "git_commit": "abc1234",
        "provider": "deepseek",
        "model": "deepseek-chat",
        "config": {"max_questions": 3},
        "started_at": "2026-11-23T18:00:00",
        "finished_at": "2026-11-23T18:02:00",
        "n_planned": 3,
        "n_executed": len(records),
        "n_skipped": 0,
        "skip_reason": None,
        "cases": records,
        "budget_usage": {
            "n_cases_recorded": len(records),
            "total_tokens": sum(r["total_tokens"] for r in records),
        },
        "cost": {
            "known_usage": {"total_tokens": sum(r["total_tokens"] for r in records)},
            "estimated_cost_cny": 0.123,
            "estimate_only": True,
            "note": "费用为按所配单价估算，实际账单以 Provider 为准。",
        },
    }
    snapshot.update(overrides)
    return snapshot


def _review_records():
    from datetime import date

    from app.evaluation.agent_quality.human_review import (
        HumanReviewRecord,
        SemanticJudgment,
    )
    from app.evaluation.agent_quality.schema import ReviewStatus

    return [
        HumanReviewRecord(
            case_id="c1-001",
            evaluation_run_id="aq-report-test",
            dataset_sha256="x",
            review_status=ReviewStatus.REVIEWED,
            claim_support=SemanticJudgment.SUPPORTED,
            answer_completeness=SemanticJudgment.SUPPORTED,
            refusal_correctness=SemanticJudgment.SUPPORTED,
            reviewer_notes="ok",
            source_row=2,
        ),
        HumanReviewRecord(
            case_id="c1-002",
            evaluation_run_id="aq-report-test",
            dataset_sha256="x",
            review_status=ReviewStatus.REVIEWED,
            claim_support=SemanticJudgment.UNSUPPORTED,
            answer_completeness=SemanticJudgment.SUPPORTED,
            refusal_correctness=SemanticJudgment.SUPPORTED,
            reviewer_notes="结论夸大",
            source_row=3,
        ),
    ]


# ---------------------------------------------------------------------------
# 报告结构
# ---------------------------------------------------------------------------


def test_report_has_all_required_sections():
    report = build_derived_report(_snapshot_with([_record("c1-001")]), _dataset())

    for key in (
        "meta",
        "execution",
        "engineering",
        "metrics",
        "diagnostics",
        "review",
        "cost",
        "limitations",
        "generated_at",
        "generator_version",
    ):
        assert key in report, f"missing section: {key}"

    assert report["meta"]["evaluation_run_id"] == "aq-report-test"
    assert report["meta"]["dataset_sha256"]
    assert report["meta"]["git_commit"] == "abc1234"
    assert report["generator_version"] == REPORT_GENERATOR_VERSION
    assert report["execution"]["n_executed"] == 1


def test_report_sections_cover_task_requirements():
    report = build_derived_report(
        _snapshot_with([_record("c1-001"), _record("c1-002")]),
        _dataset(),
        _review_records(),
    )
    # 3 工程失败统计 / 7 token·调用·延迟
    assert "status_counts" in report["engineering"]
    assert report["engineering"]["llm_calls_total"] == 4
    # 8 失败分层
    assert "counts_by_primary" in report["diagnostics"]
    # 9 人审覆盖
    assert report["review"]["available"] is True
    assert report["review"]["progress"]["total"] == 2
    # 10 未审核 / 不可判定
    assert report["review"]["progress"]["not_evaluated"] >= 0
    assert "limitations" in report


def test_engineering_failures_excluded_from_business_denominator():
    snapshot = _snapshot_with(
        [
            _record("c1-001"),
            _record("c1-002", status="llm_timeout", answer=None, evidence=[], citation_audit=None),
        ]
    )
    report = build_derived_report(snapshot, _dataset())
    # 2 次运行，1 次工程失败 → 业务层只看 1 题。
    assert report["engineering"]["n_runs"] == 2
    assert report["engineering"]["n_engineering_failure"] == 1
    assert report["metrics"]["retrieval"]["questions"] == 1
    assert report["execution"]["n_executed"] == 2


def test_small_sample_not_reportable_and_zero_zero_is_na():
    report = build_derived_report(_snapshot_with([_record("c1-001")]), _dataset())
    behavior = report["metrics"]["answer_auto"]["behavior_accuracy_auto"]
    assert behavior["reportable"] is False  # n=1 < 10
    # 0/0：没有 research 核验 → rate=None → n/a
    verification = report["metrics"]["citation"]["verification"]
    assert verification["quote_verified_rate"]["rate"] is None


def test_p95_uses_nearest_rank_real_observation():
    latencies = [100.0, 200.0, 300.0, 400.0, 500.0, 600.0, 700.0, 800.0, 900.0, 30000.0]
    records = [
        _record(f"c1-{i:03d}", latency_ms=latency)
        for i, latency in enumerate(latencies, start=1)
    ]
    # 用 10 题数据集跑 p95
    dataset = AgentQualityDataset.model_validate(
        {
            "version": "v2-p95",
            "cases": [
                _case(f"c1-{i:03d}") for i in range(1, 11)
            ],
        }
    )
    report = build_derived_report(_snapshot_with(records), dataset)
    assert report["metrics"]["engineering"]["latency_p95_ms"] == 30000.0


def test_auto_completeness_does_not_impersonate_human_semantics():
    report = build_derived_report(
        _snapshot_with([_record("c1-001"), _record("c1-002")]),
        _dataset(),
        _review_records(),
    )
    # 自动列存在且标注为自动；人工列在 review 分表里独立出现。
    auto = report["metrics"]["answer_auto"]["answer_completeness"]
    assert auto["reportable"] is False
    human = report["review"]["semantic_quality"]["claim_support"]
    assert human["n_decidable"] == 2
    assert human["rate"] == 0.5
    limitations = " ".join(report["limitations"])
    assert "弱代理" in limitations or "proxy" in limitations.lower()


def test_report_marks_unreviewed_and_undecidable():
    report = build_derived_report(
        _snapshot_with([_record("c1-001"), _record("c1-002"), _record("c1-003")]),
        _dataset(),
        _review_records(),  # 只覆盖 2/3 题
    )
    progress = report["review"]["progress"]
    assert progress["total"] == 2  # 分母 = 人审表里的记录
    assert report["review"]["coverage"] is not None  # 与执行快照对齐的覆盖说明


def test_report_without_review_is_explicit_not_silent():
    report = build_derived_report(_snapshot_with([_record("c1-001")]), _dataset())
    assert report["review"]["available"] is False
    assert report["review"]["reason"]
    # 人审缺失时，语义质量字段不得出现伪造数字。
    assert report["review"].get("semantic_quality") is None


# ---------------------------------------------------------------------------
# Markdown 渲染与写出
# ---------------------------------------------------------------------------


def test_markdown_contains_core_numbers_matching_json():
    snapshot = _snapshot_with([_record("c1-001"), _record("c1-002")])
    report = build_derived_report(snapshot, _dataset(), _review_records())
    md = render_markdown(report)

    assert report["meta"]["evaluation_run_id"] in md
    assert str(report["execution"]["n_executed"]) in md
    assert report["meta"]["dataset_sha256"][:12] in md
    assert report["diagnostics"]["counts_by_primary"]["semantic"] == 1
    # n/a 与计数式呈现
    assert "n/a" in md
    # 不含密钥 / reasoning
    assert "api_key" not in md.lower()
    assert "reasoning" not in md.lower()


def test_markdown_renders_rates_only_when_reportable():
    # n=2 → 比率一律以计数呈现，不出现百分比。
    report = build_derived_report(
        _snapshot_with([_record("c1-001"), _record("c1-002")]), _dataset()
    )
    md = render_markdown(report)
    assert "%" not in md


def test_write_report_writes_json_and_md_without_touching_source(tmp_path: Path):
    snapshot_path = tmp_path / "agent_quality_aq-report-test.json"
    snapshot_path.write_text(
        json.dumps(_snapshot_with([_record("c1-001")]), ensure_ascii=False),
        encoding="utf-8",
    )
    before = snapshot_path.read_bytes()
    report = build_derived_report(_snapshot_with([_record("c1-001")]), _dataset())

    json_path, md_path = write_report(report, tmp_path)

    assert json_path.exists() and md_path.exists()
    assert json_path != snapshot_path
    assert md_path != snapshot_path
    assert json_path.name.startswith("agent_quality_aq-report-test")
    assert json_path.name.endswith(".report.json")
    assert md_path.name.endswith(".report.md")
    assert snapshot_path.read_bytes() == before
    # JSON 落盘内容与内存报告一致（除生成时间外）。
    on_disk = json.loads(json_path.read_text(encoding="utf-8"))
    assert on_disk["meta"] == report["meta"]


def test_report_deterministic_between_calls():
    snapshot = _snapshot_with([_record("c1-001")])
    first = build_derived_report(snapshot, _dataset())
    second = build_derived_report(snapshot, _dataset())
    first.pop("generated_at")
    second.pop("generated_at")
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_report_rejects_snapshot_case_unknown_to_dataset():
    snapshot = _snapshot_with([_record("c9-999")])
    import pytest

    with pytest.raises(Exception):
        build_derived_report(snapshot, _dataset())
