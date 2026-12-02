"""P0-4 M4：人工语义审核（CSV 读写 + HumanReview 模型 + 诊断集成 + 进度统计）。

这些测试守的是「人审数据不被误读、不被误绑、不被覆盖」：

- **状态不冒充**：未审核（unreviewed/not_evaluated）、已审（reviewed）、
  待修订（disputed/needs_revision）三态分明；语义判断四值
  supported / unsupported / uncertain / not_applicable 与「没填」严格区分。
- **绑定可校验**：每行携带 ``evaluation_run_id`` + ``dataset_sha256``，
  旧审核结果绑不上新的运行输出。
- **模板不预填**：导出的模板一律 unreviewed、判断列全空——
  模型自评结果绝不允许直接写成已审核状态。
- **合并不覆盖**：重导 / 部分填写的人审表合并进既有记录时空白可补、
  已有结论不动、备注追加保留。
- **进度与质量分表**：审核进度（分母 = 全部待审样本）与语义质量指标
  （分母 = 已审且可判定的样本）分开统计，互不借用分母。

纯函数 + 临时目录 IO，不连库、不调模型：
``python -m pytest tests/test_agent_quality_human_review.py --noconftest -q``
"""

from __future__ import annotations

import csv
import json
from datetime import date
from pathlib import Path

import pytest

from app.evaluation.agent_quality.diagnostics import (
    DiagnosticInput,
    diagnose,
    diagnose_all,
    summarize_diagnostics,
)
from app.evaluation.agent_quality.human_review import (
    CSV_COLUMNS,
    READONLY_COLUMNS,
    HumanReviewError,
    HumanReviewRecord,
    SemanticJudgment,
    export_review_template,
    load_review_csv,
    merge_reviews,
    review_progress,
    semantic_quality,
    to_diagnostic_review,
)
from app.evaluation.agent_quality.metrics import (
    CaseRun,
    CitationAuditRecord,
    EvidenceItem,
)
from app.evaluation.agent_quality.schema import (
    AgentQualityDataset,
    QuestionCase,
    ReviewStatus,
)

RUN_ID = "aq-20261123-180000"
DATASET_SHA = "3f2a" * 16  # 任意 64 字符指纹，只做相等校验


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
            "cases": [
                _case("c1-001"),
                _case("c1-002"),
                _case("c1-003"),
            ],
        }
    )


def _write_csv(path: Path, rows: list[dict], columns=None) -> None:
    """模拟人工填表：按模板列写 CSV（UTF-8-SIG，csv 模块负责引号/换行转义）。"""
    header = list(columns or READONLY_COLUMNS + CSV_COLUMNS)
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=header)
        writer.writeheader()
        for row in rows:
            writer.writerow({name: row.get(name, "") for name in header})


def _template_row(case_id: str, **overrides) -> dict:
    row = {
        "case_id": case_id,
        "category": "single_paper_fact",
        "expected_behavior": "answer",
        "question": f"What does document {{first}} use in {case_id}?",
        "evaluation_run_id": RUN_ID,
        "dataset_sha256": DATASET_SHA,
        "review_status": "unreviewed",
        "claim_support": "",
        "answer_completeness": "",
        "refusal_correctness": "",
        "reviewer_notes": "",
        "reviewer_id": "",
        "reviewed_at": "",
    }
    row.update(overrides)
    return row


# ---------------------------------------------------------------------------
# 导出模板
# ---------------------------------------------------------------------------


def test_export_template_creates_unreviewed_rows(tmp_path: Path):
    out = export_review_template(
        _dataset(), RUN_ID, DATASET_SHA, tmp_path / "review.csv"
    )

    assert out.exists()
    raw = out.read_bytes()
    # UTF-8-SIG：Excel 直接双击打开不乱码。
    assert raw.startswith(b"\xef\xbb\xbf")

    rows = list(csv.DictReader(out.read_text(encoding="utf-8-sig").splitlines()))
    assert [row["case_id"] for row in rows] == ["c1-001", "c1-002", "c1-003"]
    for row in rows:
        assert row["review_status"] == "unreviewed"
        assert row["claim_support"] == ""
        assert row["answer_completeness"] == ""
        assert row["refusal_correctness"] == ""
        assert row["reviewer_notes"] == ""
        assert row["evaluation_run_id"] == RUN_ID
        assert row["dataset_sha256"] == DATASET_SHA


def test_export_template_never_prefills_review_state(tmp_path: Path):
    """模板里绝不允许出现已审核状态或预填判断——那是模型自评冒充人工。"""
    out = export_review_template(
        _dataset(), RUN_ID, DATASET_SHA, tmp_path / "review.csv"
    )
    body = out.read_text(encoding="utf-8-sig").splitlines()
    joined = "\n".join(body[1:])  # 跳过表头
    # 精确到单元格值：",reviewed" 不会误伤 ",unreviewed"。
    assert ",reviewed" not in joined
    assert "supported" not in joined
    assert "unsupported" not in joined
    assert "disputed" not in joined


def test_template_roundtrips_through_load(tmp_path: Path):
    out = export_review_template(
        _dataset(), RUN_ID, DATASET_SHA, tmp_path / "review.csv"
    )
    records = load_review_csv(
        out,
        expected_case_ids={"c1-001", "c1-002", "c1-003"},
        evaluation_run_id=RUN_ID,
        dataset_sha256=DATASET_SHA,
    )
    assert [r.case_id for r in records] == ["c1-001", "c1-002", "c1-003"]
    assert all(r.review_status is ReviewStatus.UNREVIEWED for r in records)
    assert all(r.claim_support is None for r in records)


# ---------------------------------------------------------------------------
# 导入与校验
# ---------------------------------------------------------------------------


def test_roundtrip_preserves_judgments_notes_and_unicode(tmp_path: Path):
    tricky_notes = '备注, with "quotes"\nand newline；中文分号'
    rows = [
        _template_row(
            "c1-001",
            review_status="reviewed",
            claim_support="supported",
            answer_completeness="unsupported",
            refusal_correctness="supported",
            reviewer_notes=tricky_notes,
            reviewer_id="reviewer-a",
            reviewed_at="2026-11-23",
        ),
        _template_row("c1-002"),
        _template_row(
            "c1-003",
            review_status="needs_revision",
            claim_support="uncertain",
            reviewer_notes="引文页码对不上，需要复核",
        ),
    ]
    path = tmp_path / "filled.csv"
    _write_csv(path, rows)

    records = load_review_csv(
        path,
        expected_case_ids={"c1-001", "c1-002", "c1-003"},
        evaluation_run_id=RUN_ID,
        dataset_sha256=DATASET_SHA,
    )

    by_id = {r.case_id: r for r in records}
    assert by_id["c1-001"].review_status is ReviewStatus.REVIEWED
    assert by_id["c1-001"].claim_support is SemanticJudgment.SUPPORTED
    assert by_id["c1-001"].answer_completeness is SemanticJudgment.UNSUPPORTED
    assert by_id["c1-001"].refusal_correctness is SemanticJudgment.SUPPORTED
    assert by_id["c1-001"].reviewer_notes == tricky_notes
    assert by_id["c1-001"].reviewer_id == "reviewer-a"
    assert by_id["c1-001"].reviewed_at == date(2026, 11, 23)
    assert by_id["c1-001"].evaluation_run_id == RUN_ID

    assert by_id["c1-002"].review_status is ReviewStatus.UNREVIEWED
    # needs_revision 别名 → DISPUTED；uncertain 是判断值，不是没填。
    assert by_id["c1-003"].review_status is ReviewStatus.DISPUTED
    assert by_id["c1-003"].claim_support is SemanticJudgment.UNCERTAIN


def test_header_only_csv_returns_empty_list(tmp_path: Path):
    path = tmp_path / "empty.csv"
    _write_csv(path, [])
    records = load_review_csv(
        path,
        expected_case_ids={"c1-001"},
        evaluation_run_id=RUN_ID,
        dataset_sha256=DATASET_SHA,
    )
    assert records == []


def test_missing_file_raises(tmp_path: Path):
    with pytest.raises(HumanReviewError):
        load_review_csv(
            tmp_path / "nope.csv",
            expected_case_ids={"c1-001"},
            evaluation_run_id=RUN_ID,
            dataset_sha256=DATASET_SHA,
        )


def test_unknown_column_rejected(tmp_path: Path):
    columns = list(READONLY_COLUMNS + CSV_COLUMNS) + ["auto_score"]
    path = tmp_path / "bad_cols.csv"
    _write_csv(path, [_template_row("c1-001")], columns=columns)
    with pytest.raises(HumanReviewError) as excinfo:
        load_review_csv(
            path,
            expected_case_ids={"c1-001"},
            evaluation_run_id=RUN_ID,
            dataset_sha256=DATASET_SHA,
        )
    assert "auto_score" in str(excinfo.value)


def test_missing_required_column_rejected(tmp_path: Path):
    columns = [c for c in READONLY_COLUMNS + CSV_COLUMNS if c != "review_status"]
    path = tmp_path / "missing_col.csv"
    _write_csv(path, [_template_row("c1-001")], columns=columns)
    with pytest.raises(HumanReviewError) as excinfo:
        load_review_csv(
            path,
            expected_case_ids={"c1-001"},
            evaluation_run_id=RUN_ID,
            dataset_sha256=DATASET_SHA,
        )
    assert "review_status" in str(excinfo.value)


def test_invalid_enum_value_rejected(tmp_path: Path):
    path = tmp_path / "bad_enum.csv"
    _write_csv(path, [_template_row("c1-001", claim_support="maybe")])
    with pytest.raises(HumanReviewError) as excinfo:
        load_review_csv(
            path,
            expected_case_ids={"c1-001"},
            evaluation_run_id=RUN_ID,
            dataset_sha256=DATASET_SHA,
        )
    assert "maybe" in str(excinfo.value)
    assert "row 2" in str(excinfo.value)


def test_invalid_review_status_rejected(tmp_path: Path):
    path = tmp_path / "bad_status.csv"
    _write_csv(path, [_template_row("c1-001", review_status="approved")])
    with pytest.raises(HumanReviewError) as excinfo:
        load_review_csv(
            path,
            expected_case_ids={"c1-001"},
            evaluation_run_id=RUN_ID,
            dataset_sha256=DATASET_SHA,
        )
    assert "approved" in str(excinfo.value)


def test_unknown_case_id_rejected(tmp_path: Path):
    path = tmp_path / "unknown_case.csv"
    _write_csv(path, [_template_row("c9-999")])
    with pytest.raises(HumanReviewError) as excinfo:
        load_review_csv(
            path,
            expected_case_ids={"c1-001"},
            evaluation_run_id=RUN_ID,
            dataset_sha256=DATASET_SHA,
        )
    assert "c9-999" in str(excinfo.value)


def test_duplicate_case_id_rejected(tmp_path: Path):
    path = tmp_path / "dup.csv"
    _write_csv(path, [_template_row("c1-001"), _template_row("c1-001")])
    with pytest.raises(HumanReviewError) as excinfo:
        load_review_csv(
            path,
            expected_case_ids={"c1-001"},
            evaluation_run_id=RUN_ID,
            dataset_sha256=DATASET_SHA,
        )
    assert "duplicate" in str(excinfo.value)


def test_evaluation_run_id_mismatch_rejected(tmp_path: Path):
    """旧审核表绑不上新运行——绑定列是硬校验，不是提示。"""
    path = tmp_path / "wrong_run.csv"
    _write_csv(path, [_template_row("c1-001", evaluation_run_id="aq-20261101")])
    with pytest.raises(HumanReviewError) as excinfo:
        load_review_csv(
            path,
            expected_case_ids={"c1-001"},
            evaluation_run_id=RUN_ID,
            dataset_sha256=DATASET_SHA,
        )
    assert "evaluation_run_id" in str(excinfo.value)
    assert "aq-20261101" in str(excinfo.value)


def test_dataset_sha_mismatch_rejected(tmp_path: Path):
    path = tmp_path / "wrong_sha.csv"
    _write_csv(path, [_template_row("c1-001", dataset_sha256="0" * 64)])
    with pytest.raises(HumanReviewError) as excinfo:
        load_review_csv(
            path,
            expected_case_ids={"c1-001"},
            evaluation_run_id=RUN_ID,
            dataset_sha256=DATASET_SHA,
        )
    assert "dataset_sha256" in str(excinfo.value)


def test_reviewed_row_without_any_judgment_rejected(tmp_path: Path):
    path = tmp_path / "empty_reviewed.csv"
    _write_csv(path, [_template_row("c1-001", review_status="reviewed")])
    with pytest.raises(HumanReviewError) as excinfo:
        load_review_csv(
            path,
            expected_case_ids={"c1-001"},
            evaluation_run_id=RUN_ID,
            dataset_sha256=DATASET_SHA,
        )
    assert "judgment" in str(excinfo.value)


def test_unreviewed_row_with_judgments_rejected(tmp_path: Path):
    """填了判断却忘改状态 = 半成品行，宁可报错也不静默当作已审。"""
    path = tmp_path / "half_filled.csv"
    _write_csv(path, [_template_row("c1-001", claim_support="supported")])
    with pytest.raises(HumanReviewError) as excinfo:
        load_review_csv(
            path,
            expected_case_ids={"c1-001"},
            evaluation_run_id=RUN_ID,
            dataset_sha256=DATASET_SHA,
        )
    assert "unreviewed" in str(excinfo.value)


def test_invalid_reviewed_at_rejected(tmp_path: Path):
    path = tmp_path / "bad_date.csv"
    _write_csv(
        path,
        [
            _template_row(
                "c1-001",
                review_status="reviewed",
                claim_support="supported",
                reviewed_at="2026-13-45",
            )
        ],
    )
    with pytest.raises(HumanReviewError) as excinfo:
        load_review_csv(
            path,
            expected_case_ids={"c1-001"},
            evaluation_run_id=RUN_ID,
            dataset_sha256=DATASET_SHA,
        )
    assert "reviewed_at" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 转换到 M3 诊断
# ---------------------------------------------------------------------------


def _record(case_id="c1-001", **overrides) -> HumanReviewRecord:
    payload = {
        "case_id": case_id,
        "evaluation_run_id": RUN_ID,
        "dataset_sha256": DATASET_SHA,
        "review_status": ReviewStatus.REVIEWED,
        "claim_support": SemanticJudgment.SUPPORTED,
        "answer_completeness": SemanticJudgment.SUPPORTED,
        "refusal_correctness": SemanticJudgment.SUPPORTED,
        "reviewer_notes": "ok",
        "reviewer_id": "reviewer-a",
        "reviewed_at": date(2026, 11, 23),
        "source_row": 2,
    }
    payload.update(overrides)
    return HumanReviewRecord(**payload)


def test_to_diagnostic_review_maps_four_value_judgments():
    mapped = to_diagnostic_review(_record())
    assert mapped.status is ReviewStatus.REVIEWED
    assert mapped.claim_support is True
    assert mapped.answer_completeness is True
    assert mapped.behavior_correct is True  # refusal_correctness → M3 的 behavior_correct
    assert mapped.source_reference == "human_review.csv#row=2"
    assert mapped.reviewer == "reviewer-a"

    uncertain = to_diagnostic_review(
        _record(claim_support=SemanticJudgment.UNCERTAIN)
    )
    assert uncertain.claim_support is None

    n_a = to_diagnostic_review(
        _record(claim_support=SemanticJudgment.NOT_APPLICABLE)
    )
    assert n_a.claim_support is None

    unsupported = to_diagnostic_review(
        _record(claim_support=SemanticJudgment.UNSUPPORTED)
    )
    assert unsupported.claim_support is False


def _run(question_id="c1-001", **overrides) -> CaseRun:
    payload = {
        "question_id": question_id,
        "category": "single_paper_fact",
        "expected_behavior": "answer",
        "status": "completed",
        "answer": "The detector uses log-mel spectrogram features.",
        "expected_chunk_ids": (11,),
        "evidence": (EvidenceItem(document_id=31, chunk_id=11, page_start=2, page_end=2),),
        "citation_audit": CitationAuditRecord(
            total_claims=1, supported=1, has_any_citation=True
        ),
        "llm_calls": 2,
        "latency_ms": 1200.0,
    }
    payload.update(overrides)
    return CaseRun(**payload)


def _diagnose_with(record: HumanReviewRecord | None, run=None, case=None) -> dict:
    return diagnose(
        DiagnosticInput(
            case=case or _case(record.case_id if record else "c1-001"),
            run=run or _run(),
            review=to_diagnostic_review(record) if record else None,
        )
    )


def test_diagnose_engineering_still_highest_priority_with_review():
    run = _run(status="llm_timeout", answer=None)
    result = _diagnose_with(_record(claim_support=SemanticJudgment.UNSUPPORTED), run=run)
    assert result["primary_failure_layer"] == "engineering"
    assert result["layer_checks"]["semantic"] == "not_executed"


def test_diagnose_human_confirmed_unsupported_claim_is_semantic_failure():
    result = _diagnose_with(_record(claim_support=SemanticJudgment.UNSUPPORTED))
    assert result["primary_failure_layer"] == "semantic"
    assert "semantic_unsupported_claim" in result["failure_reasons"]
    # 诊断必须能追溯回人审记录。
    assert result["record_reference"] == "human_review.csv#row=2"


def test_diagnose_human_confirmed_incomplete_answer_is_semantic_failure():
    result = _diagnose_with(_record(answer_completeness=SemanticJudgment.UNSUPPORTED))
    assert result["primary_failure_layer"] == "semantic"
    assert "semantic_incomplete_answer" in result["failure_reasons"]


def test_diagnose_human_confirmed_wrong_behavior_is_semantic_failure():
    result = _diagnose_with(_record(refusal_correctness=SemanticJudgment.UNSUPPORTED))
    assert result["primary_failure_layer"] == "semantic"
    assert "semantic_wrong_behavior" in result["failure_reasons"]


def test_diagnose_multiple_semantic_reasons_preserved():
    result = _diagnose_with(
        _record(
            claim_support=SemanticJudgment.UNSUPPORTED,
            answer_completeness=SemanticJudgment.UNSUPPORTED,
        )
    )
    assert result["failure_reasons"] == [
        "semantic_incomplete_answer",
        "semantic_unsupported_claim",
    ]


def test_diagnose_unreviewed_stays_not_evaluated():
    result = _diagnose_with(_record(review_status=ReviewStatus.UNREVIEWED, claim_support=None, answer_completeness=None, refusal_correctness=None))
    assert result["primary_failure_layer"] == "not_evaluated"
    assert "semantic_missing_review" in result["not_evaluated_reasons"]


def test_diagnose_all_supported_is_none():
    result = _diagnose_with(_record())
    assert result["primary_failure_layer"] == "none"
    assert result["evaluation_status"] == "evaluated"


# ---------------------------------------------------------------------------
# 合并（防覆盖）
# ---------------------------------------------------------------------------


def test_merge_fills_blanks_and_keeps_existing_conclusions():
    existing = _record()
    incoming = _record(
        claim_support=None,
        answer_completeness=None,
        refusal_correctness=None,
        reviewer_notes="",
        source_row=None,
    )
    merged, problems = merge_reviews([existing], [incoming])
    assert problems == []
    assert merged[0].claim_support is SemanticJudgment.SUPPORTED
    assert merged[0].answer_completeness is SemanticJudgment.SUPPORTED
    assert merged[0].refusal_correctness is SemanticJudgment.SUPPORTED
    assert merged[0].review_status is ReviewStatus.REVIEWED  # 不降级
    assert "ok" in merged[0].reviewer_notes


def test_merge_refuses_to_overwrite_filled_judgment():
    existing = _record(claim_support=SemanticJudgment.SUPPORTED)
    incoming = _record(claim_support=SemanticJudgment.UNSUPPORTED)
    merged, problems = merge_reviews([existing], [incoming])
    assert problems, "覆盖既有审核结论必须被拒绝并记录"
    assert any("claim_support" in p for p in problems)
    assert merged[0].claim_support is SemanticJudgment.SUPPORTED


def test_merge_appends_notes_and_adds_new_cases():
    existing = _record(reviewer_notes="第一轮：通过")
    incoming_new = _record(
        "c1-002",
        claim_support=SemanticJudgment.UNSUPPORTED,
        reviewer_notes="新题：结论夸大",
    )
    incoming_rev = _record(reviewer_notes="第二轮：补充确认")
    merged, problems = merge_reviews([existing], [incoming_new, incoming_rev])

    ids = {r.case_id for r in merged}
    assert ids == {"c1-001", "c1-002"}
    by_id = {r.case_id: r for r in merged}
    assert "第一轮" in by_id["c1-001"].reviewer_notes
    assert "第二轮" in by_id["c1-001"].reviewer_notes
    assert by_id["c1-002"].claim_support is SemanticJudgment.UNSUPPORTED
    assert problems == []


# ---------------------------------------------------------------------------
# 审核进度统计
# ---------------------------------------------------------------------------


def _records_for_progress() -> list[HumanReviewRecord]:
    records = []
    # 6 已审：claim 3 supported / 2 unsupported / 1 uncertain
    judgments = [
        SemanticJudgment.SUPPORTED,
        SemanticJudgment.SUPPORTED,
        SemanticJudgment.SUPPORTED,
        SemanticJudgment.UNSUPPORTED,
        SemanticJudgment.UNSUPPORTED,
        SemanticJudgment.UNCERTAIN,
    ]
    for i, judgment in enumerate(judgments):
        records.append(
            _record(
                f"c1-00{i + 1}",
                claim_support=judgment,
                answer_completeness=SemanticJudgment.SUPPORTED,
                refusal_correctness=SemanticJudgment.NOT_APPLICABLE,
            )
        )
    # 3 未审 + 1 待修订
    for i in (7, 8, 9):
        records.append(
            _record(
                f"c1-00{i}",
                review_status=ReviewStatus.UNREVIEWED,
                claim_support=None,
                answer_completeness=None,
                refusal_correctness=None,
            )
        )
    records.append(
        _record("c1-010", review_status=ReviewStatus.DISPUTED, claim_support=None)
    )
    return records


def test_review_progress_counts_and_reportable_rate():
    stats = review_progress(_records_for_progress())
    assert stats["total"] == 10
    assert stats["status_counts"] == {
        "reviewed": 6,
        "unreviewed": 3,
        "disputed": 1,
    }
    assert stats["judgment_counts"]["claim_support"] == {
        "supported": 3,
        "unsupported": 2,
        "uncertain": 1,
        "not_applicable": 0,
    }
    assert stats["judgment_counts"]["refusal_correctness"]["not_applicable"] == 6
    reviewed_rate = stats["reviewed_rate"]
    assert reviewed_rate["numerator"] == 6
    assert reviewed_rate["denominator"] == 10  # 分母 = 待审核集合（全部样本）
    assert reviewed_rate["rate"] == pytest.approx(0.6)
    assert reviewed_rate["reportable"] is True  # n = 10


def test_review_progress_small_sample_not_reportable():
    records = _records_for_progress()[:9]
    stats = review_progress(records)
    assert stats["reviewed_rate"]["reportable"] is False


def test_review_progress_empty_returns_none_rate():
    stats = review_progress([])
    assert stats["total"] == 0
    assert stats["reviewed_rate"]["rate"] is None  # 0/0 → None，不是 0.0


def test_review_progress_is_order_independent():
    records = _records_for_progress()
    forward = review_progress(records)
    backward = review_progress(list(reversed(records)))
    assert json.dumps(forward, sort_keys=True) == json.dumps(backward, sort_keys=True)


# ---------------------------------------------------------------------------
# 语义质量指标（与进度分表）
# ---------------------------------------------------------------------------


def test_semantic_quality_denominator_excludes_undecidable():
    quality = semantic_quality(_records_for_progress())
    claim = quality["claim_support"]
    # 只有已审且可判定（supported/unsupported）进分母：3+2 = 5
    assert claim["n_decidable"] == 5
    assert claim["numerator"] == 3
    assert claim["rate"] == pytest.approx(0.6)
    # 不足 10 → 只报计数
    assert claim["reportable"] is False


def test_semantic_quality_empty_decidable_is_none():
    quality = semantic_quality(
        [_record(claim_support=SemanticJudgment.UNCERTAIN)]
    )
    assert quality["claim_support"]["n_decidable"] == 0
    assert quality["claim_support"]["rate"] is None


def test_semantic_quality_excludes_unreviewed_from_denominator():
    quality = semantic_quality(
        [
            _record("c1-001", claim_support=SemanticJudgment.SUPPORTED),
            _record(
                "c1-002",
                review_status=ReviewStatus.UNREVIEWED,
                claim_support=None,
                answer_completeness=None,
                refusal_correctness=None,
            ),
        ]
    )
    assert quality["claim_support"]["n_decidable"] == 1
    assert quality["claim_support"]["rate"] == 1.0
