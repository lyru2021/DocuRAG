"""P0-4 M5：统一评估入口（harness）——dry-run、付费闸门、预算、快照与 recompute。

这些测试守的是「评估入口的安全性与可复现性」：

- **默认安全**：不加 ``--enable-paid-call`` 绝不碰真实 Provider；
  dry-run 是预检，不得产出看似真实的质量指标。
- **预算硬停**：题数 / token / 调用次数 / 估算费用任一超限即停止，
  剩余题记 skipped 而不是悄悄跑完。
- **单题失败不连坐**：runner 抛异常只污染该题（记 engineering 失败），
  已完成结果立即落盘，后续题继续。
- **快照与报告分离**：原始执行快照只读；recompute 不调 Provider、
  不重跑 Agent，派生报告写到新文件，绝不覆盖快照。
- **绑定校验**：快照版本 / 数据集指纹 / 人审表绑定不匹配 → 明确报错，
  不静默降级。

纯函数 + 临时目录 IO，不连库、不调模型、不碰网络：
``python -m pytest tests/test_agent_quality_harness.py --noconftest -q``
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.evaluation.agent_quality.harness import (
    SNAPSHOT_VERSION,
    BudgetGuard,
    EvaluationBudget,
    EvaluationError,
    RunConfig,
    load_snapshot,
    project_query_payload,
    project_research_payload,
    recompute_from_snapshot,
    run_dry_run,
    run_real_evaluation,
    runs_from_snapshot,
    save_snapshot,
    validate_snapshot,
)
from app.evaluation.agent_quality.schema import (
    AgentQualityDataset,
    QuestionCase,
)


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


def _config(**overrides) -> RunConfig:
    payload = {
        "dataset_path": "evaluation/questions/v2/agent_quality_v2.json",
        "output_dir": "evaluation/results",
        "provider": "deepseek",
        "model": "deepseek-chat",
        "budget": EvaluationBudget(max_questions=10),
        "allow_paid_calls": False,
    }
    payload.update(overrides)
    return RunConfig(**payload)


def _ok_record(question_id: str, **overrides) -> dict:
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


# ---------------------------------------------------------------------------
# dry-run
# ---------------------------------------------------------------------------


def test_dry_run_is_preflight_and_calls_nothing(tmp_path: Path):
    """dry-run 是预检：不接 runner（结构上就不可能调 Provider）。"""
    result = run_dry_run(_dataset(), _config(output_dir=str(tmp_path)))

    assert result["mode"] == "dry_run"
    assert result["is_preflight"] is True
    assert "未调用" in result["preflight_note"] or "preflight" in result["preflight_note"].lower()
    # 不得出现任何看起来像质量指标的字段。
    for forbidden in ("metrics", "retrieval", "citation_validity", "diagnostics"):
        assert forbidden not in result
    assert result["n_cases"] == 3
    assert result["dataset_sha256"]  # 版本信息
    assert result["planned_questions"] == 3


def test_dry_run_reports_paid_call_gate_state(tmp_path: Path):
    result = run_dry_run(_dataset(), _config(output_dir=str(tmp_path)))
    gate = next(c for c in result["checks"] if c["name"] == "paid_call_gate")
    assert gate["status"] == "skipped"  # 未启用付费调用 → 明示

    paid = run_dry_run(
        _dataset(),
        _config(output_dir=str(tmp_path), allow_paid_calls=True),
    )
    paid_gate = next(c for c in paid["checks"] if c["name"] == "paid_call_gate")
    assert paid_gate["status"] == "passed"


def test_dry_run_flags_missing_provider_for_real_mode(tmp_path: Path):
    result = run_dry_run(
        _dataset(),
        _config(
            output_dir=str(tmp_path),
            allow_paid_calls=True,
            provider=None,
        ),
    )
    gate = next(c for c in result["checks"] if c["name"] == "paid_call_gate")
    assert gate["status"] == "failed"
    assert result["checks_passed"] is False


def test_dry_run_caps_preview_by_budget(tmp_path: Path):
    budget = EvaluationBudget(max_questions=2)
    result = run_dry_run(
        _dataset(), _config(output_dir=str(tmp_path), budget=budget)
    )
    assert result["planned_questions"] == 2
    assert result["budget"]["limits"]["max_questions"] == 2


def test_dry_run_renders_all_questions(tmp_path: Path):
    """题面占位符渲染失败（targets 不足）必须在预检暴露，而不是跑到一半崩。"""
    broken = AgentQualityDataset.model_validate(
        {
            "version": "v2-broken",
            "cases": [
                QuestionCase.model_validate(
                    {
                        "question_id": "c9-001",
                        "category": "multi_hop",
                        "endpoint": "query",
                        "question": "Compare {first} and {second}",
                        "targets": [31],
                        "expected_behavior": "answer",
                    }
                )
            ],
        }
    )
    result = run_dry_run(broken, _config(output_dir=str(tmp_path)))
    render_check = next(c for c in result["checks"] if c["name"] == "question_rendering")
    assert render_check["status"] == "failed"
    assert result["checks_passed"] is False


# ---------------------------------------------------------------------------
# 付费闸门
# ---------------------------------------------------------------------------


def test_real_evaluation_requires_explicit_authorization(tmp_path: Path):
    with pytest.raises(EvaluationError) as excinfo:
        run_real_evaluation(
            _dataset(),
            _config(output_dir=str(tmp_path)),  # allow_paid_calls=False
            runner=lambda case, question: _ok_record(case.question_id),
            snapshot_path=tmp_path / "snap.json",
        )
    assert "enable" in str(excinfo.value).lower() or "授权" in str(excinfo.value)


def test_real_evaluation_requires_provider_and_model(tmp_path: Path):
    for missing in ("provider", "model"):
        with pytest.raises(EvaluationError) as excinfo:
            run_real_evaluation(
                _dataset(),
                _config(output_dir=str(tmp_path), allow_paid_calls=True, **{missing: None}),
                runner=lambda case, question: _ok_record(case.question_id),
                snapshot_path=tmp_path / "snap.json",
            )
        assert missing in str(excinfo.value)


# ---------------------------------------------------------------------------
# 预算保护
# ---------------------------------------------------------------------------


def test_budget_guard_question_limit():
    guard = BudgetGuard(EvaluationBudget(max_questions=2))
    assert guard.allow_next(0) is None
    assert guard.allow_next(1) is None
    assert guard.allow_next(2) == "max_questions"


def test_budget_guard_token_limit_stops_after_record():
    guard = BudgetGuard(EvaluationBudget(max_questions=10, max_total_tokens=1000))
    guard.record(_ok_record("c1-001", total_tokens=800))
    assert guard.allow_next(1) is None
    guard.record(_ok_record("c1-002", total_tokens=400))
    assert guard.stop_reason() == "max_total_tokens"
    assert guard.allow_next(2) == "max_total_tokens"


def test_budget_guard_llm_call_limit():
    guard = BudgetGuard(EvaluationBudget(max_questions=10, max_llm_calls=3))
    guard.record(_ok_record("c1-001", llm_calls=2))
    guard.record(_ok_record("c1-002", llm_calls=2))
    assert guard.stop_reason() == "max_llm_calls"


def test_budget_guard_estimated_cost_limit():
    guard = BudgetGuard(
        EvaluationBudget(
            max_questions=10,
            max_estimated_cost_cny=1.0,
            price_input_cny_per_1m=2.0,
            price_output_cny_per_1m=6.0,
        )
    )
    guard.record(_ok_record("c1-001", input_tokens=1_000_000, output_tokens=0))
    # 1M input × 2 CNY/1M = 2 CNY > 1 CNY → 停
    assert guard.stop_reason() == "max_estimated_cost_cny"
    assert guard.estimated_cost_cny == pytest.approx(2.0)


def test_budget_guard_without_prices_gives_no_cost_estimate():
    guard = BudgetGuard(EvaluationBudget(max_questions=10))
    guard.record(_ok_record("c1-001"))
    assert guard.estimated_cost_cny is None
    summary = guard.summary()
    assert summary["known_usage"]["total_tokens"] == 800
    assert summary["estimate_note"]


def test_real_evaluation_stops_on_budget_and_marks_skipped(tmp_path: Path):
    budget = EvaluationBudget(max_questions=2)
    calls: list[str] = []

    def runner(case, question):
        calls.append(case.question_id)
        return _ok_record(case.question_id)

    snapshot = run_real_evaluation(
        _dataset(),
        _config(output_dir=str(tmp_path), allow_paid_calls=True, budget=budget),
        runner=runner,
        snapshot_path=tmp_path / "snap.json",
        run_id="aq-test-budget",
    )
    assert calls == ["c1-001", "c1-002"]
    assert snapshot["n_executed"] == 2
    assert snapshot["n_skipped"] == 1
    assert snapshot["skip_reason"] == "max_questions"


# ---------------------------------------------------------------------------
# 单题失败与部分结果
# ---------------------------------------------------------------------------


def test_single_case_failure_does_not_lose_completed_results(tmp_path: Path):
    def runner(case, question):
        if case.question_id == "c1-002":
            raise RuntimeError("connection reset")
        return _ok_record(case.question_id)

    snapshot = run_real_evaluation(
        _dataset(),
        _config(output_dir=str(tmp_path), allow_paid_calls=True),
        runner=runner,
        snapshot_path=tmp_path / "snap.json",
        run_id="aq-test-failure",
    )
    statuses = {case["question_id"]: case["status"] for case in snapshot["cases"]}
    assert statuses["c1-001"] == "completed"
    # runner 异常记为工程失败，不吞掉、不中断。
    assert statuses["c1-002"] == "llm_error"
    assert any(
        "RuntimeError" in (case["error_type"] or "")
        for case in snapshot["cases"]
    )
    assert statuses["c1-003"] == "completed"


def test_partial_snapshot_persisted_after_each_case(tmp_path: Path):
    observed: list[dict] = []

    def runner(case, question):
        if case.question_id == "c1-002":
            # 第二题执行时，第一题的结果必须已经在盘上。
            raw = (tmp_path / "snap.json").read_text(encoding="utf-8")
            observed.append(json.loads(raw))
        return _ok_record(case.question_id)

    run_real_evaluation(
        _dataset(),
        _config(output_dir=str(tmp_path), allow_paid_calls=True),
        runner=runner,
        snapshot_path=tmp_path / "snap.json",
        run_id="aq-test-partial",
    )
    assert observed, "第二题执行时应已能读到部分快照"
    assert observed[0]["cases"][0]["question_id"] == "c1-001"


def test_snapshot_holds_usage_and_no_secrets(tmp_path: Path):
    snapshot = run_real_evaluation(
        _dataset(),
        _config(output_dir=str(tmp_path), allow_paid_calls=True),
        runner=lambda case, question: _ok_record(case.question_id),
        snapshot_path=tmp_path / "snap.json",
        run_id="aq-test-usage",
    )
    assert snapshot["budget_usage"]["total_tokens"] == 3 * 800
    assert snapshot["cost"]["estimate_only"] is True
    # 快照不含密钥与模型内部推理字段。
    serialized = json.dumps(snapshot)
    assert "api_key" not in serialized
    assert "reasoning" not in serialized
    assert "secret" not in serialized.lower()


# ---------------------------------------------------------------------------
# 快照校验与 recompute
# ---------------------------------------------------------------------------


def _write_snapshot(tmp_path: Path, **overrides) -> Path:
    path = tmp_path / "snap.json"
    snapshot = {
        "snapshot_version": SNAPSHOT_VERSION,
        "kind": "execution_snapshot",
        "evaluation_run_id": "aq-test-recompute",
        "mode": "real",
        "dataset_version": _dataset().version,
        "dataset_sha256": None,  # 由调用处填充
        "git_commit": None,
        "provider": "deepseek",
        "model": "deepseek-chat",
        "config": {},
        "started_at": "2026-11-23T18:00:00",
        "finished_at": "2026-11-23T18:01:00",
        "n_planned": 3,
        "n_executed": 3,
        "n_skipped": 0,
        "skip_reason": None,
        "cases": [_ok_record("c1-001"), _ok_record("c1-002")],
        "budget_usage": {},
        "cost": {},
    }
    snapshot.update(overrides)
    save_snapshot(snapshot, path)
    return path


def test_save_and_load_snapshot_roundtrip(tmp_path: Path):
    from app.evaluation.agent_quality.dataset import dataset_sha256

    ds = _dataset()
    path = _write_snapshot(tmp_path, dataset_sha256=dataset_sha256(ds))
    loaded = load_snapshot(path)
    assert loaded["evaluation_run_id"] == "aq-test-recompute"
    assert loaded["cases"][0]["question_id"] == "c1-001"


def test_validate_snapshot_detects_structure_problems():
    problems = validate_snapshot({"snapshot_version": 99, "kind": "weird"})
    assert any("snapshot_version" in p for p in problems)
    assert any("kind" in p for p in problems)


def test_validate_snapshot_detects_dataset_mismatch():
    ds = _dataset()
    problems = validate_snapshot(
        {"snapshot_version": SNAPSHOT_VERSION, "kind": "execution_snapshot",
         "dataset_sha256": "0" * 64, "cases": []},
        dataset=ds,
    )
    assert any("dataset_sha256" in p for p in problems)


def test_recompute_rejects_dataset_version_mismatch(tmp_path: Path):
    from app.evaluation.agent_quality.dataset import dataset_sha256

    path = _write_snapshot(tmp_path, dataset_sha256="f" * 64)
    with pytest.raises(EvaluationError) as excinfo:
        recompute_from_snapshot(path, _dataset())
    assert "dataset_sha256" in str(excinfo.value)


def test_recompute_rejects_broken_snapshot(tmp_path: Path):
    path = tmp_path / "broken.json"
    path.write_text(json.dumps({"snapshot_version": 99}), encoding="utf-8")
    with pytest.raises(EvaluationError):
        recompute_from_snapshot(path, _dataset())


def test_recompute_rejects_review_binding_mismatch(tmp_path: Path):
    from app.evaluation.agent_quality.dataset import dataset_sha256

    ds = _dataset()
    path = _write_snapshot(tmp_path, dataset_sha256=dataset_sha256(ds))
    review_path = tmp_path / "review.csv"
    review_path.write_text(
        "case_id,evaluation_run_id,dataset_sha256,review_status,claim_support,"
        "answer_completeness,refusal_correctness,reviewer_notes,reviewer_id,reviewed_at\n"
        f"c1-001,OTHER-RUN,{dataset_sha256(ds)},reviewed,supported,supported,"
        "supported,note,r1,2026-11-23\n",
        encoding="utf-8-sig",
    )
    with pytest.raises(EvaluationError):
        recompute_from_snapshot(path, ds, human_review_path=review_path)


def test_recompute_without_review_is_explicit(tmp_path: Path):
    from app.evaluation.agent_quality.dataset import dataset_sha256

    ds = _dataset()
    path = _write_snapshot(tmp_path, dataset_sha256=dataset_sha256(ds))
    report = recompute_from_snapshot(path, ds)
    assert report["review"]["available"] is False
    assert report["review"]["reason"]
    assert report["meta"]["provider_invoked"] is False
    assert report["meta"]["mode"] == "recompute"


def test_recompute_does_not_touch_snapshot_file(tmp_path: Path):
    from app.evaluation.agent_quality.dataset import dataset_sha256

    ds = _dataset()
    path = _write_snapshot(tmp_path, dataset_sha256=dataset_sha256(ds))
    before = path.read_bytes()
    recompute_from_snapshot(path, ds)
    recompute_from_snapshot(path, ds)
    assert path.read_bytes() == before


def test_recompute_is_deterministic(tmp_path: Path):
    from app.evaluation.agent_quality.dataset import dataset_sha256

    ds = _dataset()
    path = _write_snapshot(tmp_path, dataset_sha256=dataset_sha256(ds))
    first = dict(recompute_from_snapshot(path, ds))
    second = dict(recompute_from_snapshot(path, ds))
    # 时间戳等非确定性元数据不破坏核心结果可比性。
    first.pop("generated_at", None)
    second.pop("generated_at", None)
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_runs_from_snapshot_rebuilds_case_runs():
    snapshot = {
        "cases": [
            _ok_record("c1-001", evidence=[]),
            _ok_record(
                "c1-002",
                status="llm_timeout",
                answer=None,
                evidence=[],
                citation_audit=None,
                http_status=None,
            ),
        ]
    }
    runs = runs_from_snapshot(snapshot)
    assert [run.question_id for run, _ in runs] == ["c1-001", "c1-002"]
    first, cited = runs[0]
    assert first.expected_chunk_ids == (11,)
    assert cited == (31,)


# ---------------------------------------------------------------------------
# 响应投影（CLI 用的纯函数）
# ---------------------------------------------------------------------------


def test_project_query_payload_maps_response_fields():
    case = _case("c1-001")
    payload = {
        "status": "completed",
        "answer": "I cannot determine this from the provided documents.",
        "llm_calls": 3,
        "tool_calls": 2,
        "input_tokens": 700,
        "output_tokens": 200,
        "total_tokens": 900,
        "error_type": None,
        "tools": [
            {"call_id": "t1", "name": "search_chunks", "status": "success", "elapsed_ms": 12.5},
            {"call_id": "t2", "name": "get_evidence", "status": "success", "elapsed_ms": 7.5},
        ],
        "evidence": [
            {"document_id": 31, "chunk_id": 11, "page_start": 2, "page_end": 2}
        ],
        "citation_audit": {
            "total_claims": 2,
            "supported": 1,
            "unsupported": [{"claim": "x"}],
            "page_mismatched": [],
            "has_any_citation": True,
        },
    }
    record = project_query_payload(
        case, payload, http_status=200, latency_ms=2500.0, expected_chunk_ids=(11,)
    )
    assert record["question_id"] == "c1-001"
    assert record["status"] == "completed"
    assert record["llm_calls"] == 3
    assert record["total_tokens"] == 900
    assert record["latency_ms"] == 2500.0
    assert record["http_status"] == 200
    assert record["expected_chunk_ids"] == [11]
    assert record["evidence"][0]["chunk_id"] == 11
    assert record["citation_audit"]["total_claims"] == 2
    assert record["citation_audit"]["unsupported"] == 1
    assert record["auto_abstained"] is True  # 拒答判定由 abstention 模块给出
    assert record["reference_answer_points"] == ["log-mel"]
    assert record["cited_document_ids"] == [31]


def test_project_query_payload_handles_error_payload():
    case = _case("c1-001")
    payload = {"status": "llm_error", "answer": None, "error_type": "timeout"}
    record = project_query_payload(
        case, payload, http_status=503, latency_ms=100.0, expected_chunk_ids=()
    )
    assert record["status"] == "llm_error"
    assert record["error_type"] == "timeout"
    assert record["citation_audit"] is None
    assert record["http_status"] == 503


def test_project_research_payload_maps_minimal_fields():
    case = _case("c1-001", endpoint="research")
    payload = {
        "status": "completed",
        "answer": "Some synthesized answer.",
        "usage": {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150, "latency_ms": 900.0},
    }
    record = project_research_payload(
        case, payload, http_status=200, latency_ms=900.0, expected_chunk_ids=()
    )
    assert record["status"] == "completed"
    assert record["answer"] == "Some synthesized answer."
    assert record["total_tokens"] == 150
    assert record["latency_ms"] == 900.0
