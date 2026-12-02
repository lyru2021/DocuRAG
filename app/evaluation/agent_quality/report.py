"""P0-4 M5：派生报告构建、快照→CaseRun 重建与 Markdown 渲染。

原始执行快照（harness 产出）与派生报告（本模块产出）严格分离：

- 快照只存"发生了什么"：逐题状态 / 用量 / 证据 / 配置 / 预算；
- 报告只存"怎么解读"：M2 指标 + M3 诊断 + M4 审核统计 + 限制边界。

同一快照 + 相同人审记录 + 相同 ``REPORT_GENERATOR_VERSION`` 产出**核心内容
一致**的报告（``generated_at`` 是唯一的非确定性字段，放在顶层，
对比时剔除即可）。

M2 的五条口径在报告层不得走样：n<10 不报百分比、0/0 写 n/a、
P95 nearest-rank、工程失败不进业务分母、字符串完整性弱代理
不冒充人工语义正确率。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from app.evaluation.agent_quality.diagnostics import (
    DiagnosticInput,
    diagnose_all,
    summarize_diagnostics,
)
from app.evaluation.agent_quality.human_review import (
    HumanReviewRecord,
    review_progress,
    semantic_quality,
    to_diagnostic_review,
)
from app.evaluation.agent_quality.metrics import (
    CaseRun,
    CitationAuditRecord,
    EvidenceItem,
    ToolCall,
    VerificationRecord,
    aggregate_metrics,
)
from app.evaluation.agent_quality.schema import AgentQualityDataset

REPORT_GENERATOR_VERSION = "agent-quality-report/1"

REPRODUCIBILITY_NOTE = (
    "同一快照、相同人审记录与相同 generator 版本产出核心内容一致的报告；"
    "generated_at 为唯一非确定性字段，位于顶层，对比时剔除。"
)


# ---------------------------------------------------------------------------
# 快照 → CaseRun 重建（recompute 的第一步，纯函数、不连库）
# ---------------------------------------------------------------------------

_CASE_RUN_FIELDS = frozenset(
    {
        "question_id",
        "category",
        "expected_behavior",
        "status",
        "error_type",
        "answer",
        "expected_chunk_ids",
        "evidence",
        "citation_audit",
        "verification",
        "tool_calls",
        "llm_calls",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "latency_ms",
        "auto_abstained",
        "reference_answer_points",
    }
)


def _rebuild_run(case: dict) -> CaseRun:
    evidence = tuple(
        EvidenceItem(
            document_id=item.get("document_id", 0),
            chunk_id=item.get("chunk_id", 0),
            page_start=item.get("page_start", 1),
            page_end=item.get("page_end", 1),
        )
        for item in case.get("evidence") or []
    )
    audit = case.get("citation_audit")

    citation_audit = (
        CitationAuditRecord(
            total_claims=audit.get("total_claims", 0),
            supported=audit.get("supported", 0),
            unsupported=audit.get("unsupported", 0),
            page_mismatched=audit.get("page_mismatched", 0),
            has_any_citation=audit.get("has_any_citation", False),
        )
        if audit
        else None
    )

    verification = case.get("verification")

    verification_record = (
        VerificationRecord(
            quote_verified=verification.get("quote_verified", 0),
            page_mismatch=verification.get("page_mismatch", 0),
            quote_mismatch=verification.get("quote_mismatch", 0),
            evidence_not_found=verification.get("evidence_not_found", 0),
        )
        if verification
        else None
    )

    tool_calls = tuple(
        ToolCall(
            name=call.get("name", ""),
            status=call.get("status", ""),
            elapsed_ms=call.get("elapsed_ms"),
            error_type=call.get("error_type"),
        )
        for call in case.get("tool_calls") or []
    )

    return CaseRun(
        question_id=case["question_id"],
        category=case.get("category", ""),
        expected_behavior=case.get("expected_behavior", "answer"),
        status=case.get("status"),
        error_type=case.get("error_type"),
        answer=case.get("answer"),
        expected_chunk_ids=tuple(case.get("expected_chunk_ids") or ()),
        evidence=evidence,
        citation_audit=citation_audit,
        verification=verification_record,
        tool_calls=tool_calls,
        llm_calls=case.get("llm_calls", 0),
        input_tokens=case.get("input_tokens", 0),
        output_tokens=case.get("output_tokens", 0),
        total_tokens=case.get("total_tokens", 0),
        latency_ms=case.get("latency_ms", 0.0),
        auto_abstained=bool(case.get("auto_abstained", False)),
        reference_answer_points=tuple(case.get("reference_answer_points") or ()),
    )


def runs_from_snapshot(snapshot: dict) -> list[tuple[CaseRun, tuple[int, ...]]]:
    """把快照 cases 重建为 CaseRun + 引用文档 ID（M3 诊断需要）。"""

    return [
        (_rebuild_run(case), tuple(case.get("cited_document_ids") or ()))
        for case in snapshot.get("cases", [])
    ]


# ---------------------------------------------------------------------------
# 报告构建
# ---------------------------------------------------------------------------


def build_derived_report(
    snapshot: dict,
    dataset: AgentQualityDataset,
    review_records: Sequence[HumanReviewRecord] | None = None,
    *,
    generated_at: str | None = None,
) -> dict:
    """从执行快照 + 题集 +（可选）人审记录构建派生报告。

    不调 Provider、不重跑 Agent、不改快照。快照里出现题集没有的
    ``question_id`` 时直接抛错——那是数据集被换过、快照已对不上当前题集。
    """

    case_index = {case.question_id: case for case in dataset.cases}
    unknown = sorted(
        {case["question_id"] for case in snapshot.get("cases", [])}
        - set(case_index)
    )

    if unknown:
        raise ValueError(
            f"snapshot contains question_id(s) not in dataset: {unknown}; "
            "dataset and snapshot no longer match"
        )

    pairs = runs_from_snapshot(snapshot)
    runs = [run for run, _ in pairs]

    review_by_id: dict[str, HumanReviewRecord] = {}
    if review_records is not None:
        review_by_id = {record.case_id: record for record in review_records}

    inputs = [
        DiagnosticInput(
            case=case_index[run.question_id],
            run=run,
            review=(
                to_diagnostic_review(review_by_id[run.question_id])
                if run.question_id in review_by_id
                else None
            ),
            cited_document_ids=cited,
        )
        for run, cited in pairs
    ]

    diagnoses = diagnose_all(inputs)
    diagnostics_summary = summarize_diagnostics(diagnoses)

    aggregated = aggregate_metrics(runs)

    if review_records is None:
        review_section = {
            "available": False,
            "reason": "未提供人审 CSV：语义层指标不可用，未审核样本记 not_evaluated",
            "progress": None,
            "semantic_quality": None,
            "coverage": None,
        }
    else:
        progress = review_progress(review_records)
        quality = semantic_quality(review_records)
        snapshot_ids = {run.question_id for run in runs}
        review_ids = {record.case_id for record in review_records}
        review_section = {
            "available": True,
            "reason": None,
            "progress": progress,
            "semantic_quality": quality,
            "coverage": {
                "n_snapshot_cases": len(snapshot_ids),
                "n_review_records": len(review_ids),
                "snapshot_cases_without_review": sorted(snapshot_ids - review_ids),
                "review_records_without_snapshot_case": sorted(
                    review_ids - snapshot_ids
                ),
            },
        }

    limitations = [
        "answer_completeness（自动列）是字符串级弱代理，不代表语义完整；"
        "人工语义正确率只看 review.semantic_quality",
        "n < 10 的比率只报计数（reportable=false），不报百分比",
        "0/0 的比率记 n/a，不写 0.0",
        "P95 为 nearest-rank 真实观测值，不插值",
        "工程失败（llm_* / budget_exceeded / planning_failed）不进入业务指标分母",
        "未审核 / 不可判定（uncertain）/ 不适用（not_applicable）单列，不默认成功",
        *diagnostics_summary["limitations"],
        REPRODUCIBILITY_NOTE,
    ]

    return {
        "report_kind": "derived_report",
        "generator_version": REPORT_GENERATOR_VERSION,
        "generated_at": generated_at
        or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "meta": {
            "evaluation_run_id": snapshot.get("evaluation_run_id"),
            "mode": "recompute",
            "source_mode": snapshot.get("mode"),
            "provider_invoked": False,
            "dataset_version": snapshot.get("dataset_version"),
            "dataset_sha256": snapshot.get("dataset_sha256"),
            "git_commit": snapshot.get("git_commit"),
            "provider": snapshot.get("provider"),
            "model": snapshot.get("model"),
        },
        "execution": {
            "n_planned": snapshot.get("n_planned"),
            "n_executed": snapshot.get("n_executed"),
            "n_skipped": snapshot.get("n_skipped"),
            "skip_reason": snapshot.get("skip_reason"),
            "config": snapshot.get("config"),
            "started_at": snapshot.get("started_at"),
            "finished_at": snapshot.get("finished_at"),
        },
        "metrics": aggregated,
        "engineering": aggregated["engineering"],
        "diagnostics": diagnostics_summary,
        "review": review_section,
        "cost": snapshot.get("cost")
        or {
            "known_usage": snapshot.get("budget_usage"),
            "estimated_cost_cny": None,
            "estimate_only": True,
            "note": "快照未携带费用估算；known_usage 为已记录用量。",
        },
        "limitations": limitations,
    }


# ---------------------------------------------------------------------------
# Markdown 渲染
# ---------------------------------------------------------------------------


def _fmt_rate(rate: dict | None) -> str:
    if rate is None:
        return "n/a"

    if rate.get("rate") is None:
        return f"{rate.get('numerator', 0)}/{rate.get('denominator', 0)} → n/a"

    if rate.get("reportable"):
        return f"{rate['numerator']}/{rate['denominator']} ({rate['rate']:.1%})"

    return f"{rate['numerator']}/{rate['denominator']}（n={rate['denominator']}<10，只报计数）"


def _fmt_value(value) -> str:
    if value is None:
        return "n/a"

    if isinstance(value, float):
        return f"{value:g}"

    return str(value)


def render_markdown(report: dict) -> str:
    meta = report["meta"]
    execution = report["execution"]
    engineering = report["engineering"]
    metrics = report["metrics"]
    diagnostics = report["diagnostics"]
    review = report["review"]
    cost = report["cost"]

    lines: list[str] = []
    add = lines.append

    add("# Agent 质量评估报告（派生）")
    add("")
    add("> 本报告由执行快照重新计算生成：未调用 Provider、未重跑 Agent。")
    add("")
    add("## 1. 运行配置与数据集版本")
    add("")
    add(f"- evaluation_run_id：`{meta['evaluation_run_id']}`")
    add(f"- 模式：{meta['mode']}（源快照 {meta['source_mode']}，provider_invoked={meta['provider_invoked']}）")
    add(f"- Provider / Model：{meta['provider']} / {meta['model']}")
    add(f"- dataset：{meta['dataset_version']}，sha256 `{meta['dataset_sha256']}`")
    add(f"- git commit：`{meta['git_commit']}`")
    add(f"- 报告生成器：{report['generator_version']}，生成时间 {report['generated_at']}")
    add("")

    add("## 2. 执行概况")
    add("")
    add(f"- 计划 {execution['n_planned']} 题，实际执行 {execution['n_executed']} 题，"
        f"跳过 {execution['n_skipped']} 题（原因：{execution['skip_reason'] or '无'}）")
    status_counts = engineering.get("status_counts") or {}
    add(f"- 状态分布：{json.dumps(status_counts, ensure_ascii=False)}")
    add("")

    add("## 3. 工程失败统计")
    add("")
    add(f"- n_runs={engineering['n_runs']}，n_evaluable={engineering['n_evaluable']}，"
        f"工程失败={engineering['n_engineering_failure']}")
    add(f"- 工具调用 {engineering['tool_calls_total']} 次，成功率 {_fmt_rate(engineering['tool_success_rate'])}")
    add(f"- LLM 调用合计 {engineering['llm_calls_total']} 次")
    add(f"- tokens：input {engineering['input_tokens_total']} / output {engineering['output_tokens_total']} / total {engineering['total_tokens']}")
    add(f"- 延迟：p50 {_fmt_value(engineering['latency_p50_ms'])} ms，p95 {_fmt_value(engineering['latency_p95_ms'])} ms（nearest-rank）")
    if engineering.get("error_type_counts"):
        add(f"- 错误类型：{json.dumps(engineering['error_type_counts'], ensure_ascii=False)}")
    add("")

    add("## 4. 检索质量（自动，分母排除工程失败）")
    add("")
    retrieval = metrics["retrieval"]
    add(f"- questions={retrieval['questions']}，带锚点题={retrieval['questions_with_anchors']}")
    add(f"- 锚点命中：{retrieval['anchors_hit']}/{retrieval['anchors_expected']}"
        f"（micro recall {_fmt_value(retrieval['evidence_recall_micro'])}）")
    add(f"- evidence_hit_rate：{_fmt_value(retrieval['evidence_hit_rate'])}（macro）")
    add(f"- 检索延迟 p95：{_fmt_value(retrieval['retrieval_latency_p95_ms'])} ms")
    add("")

    add("## 5. 引用质量（自动）")
    add("")
    citation = metrics["citation"]
    add(f"- 有引用审计的回答：{citation['answers_with_audit']} / 有引用 {citation['answers_with_citations']}")
    add(f"- claims：total {citation['total_claims']}，supported {citation['supported_claims']}，"
        f"unsupported {citation['unsupported_claims']}，page_mismatched {citation['page_mismatched_claims']}")
    add(f"- citation_validity：{_fmt_rate(citation['citation_validity'])}")
    add(f"- 引用来源正确率：{_fmt_rate(citation['citation_source_accuracy'])}")
    add(f"- 页码对应准确性：{_fmt_rate(citation['page_accuracy'])}")
    verification = citation["verification"]
    add(f"- 逐字核验：verified {verification['quote_verified']}，"
        f"page_mismatch {verification['page_mismatch']}，"
        f"quote_mismatch {verification['quote_mismatch']}，"
        f"not_found {verification['evidence_not_found']}，"
        f"rate {_fmt_rate(verification['quote_verified_rate'])}")
    add("")

    add("## 6. 回答质量（自动列 + 人工列分表）")
    add("")
    answer_auto = metrics["answer_auto"]
    add("### 自动（弱代理，不代表语义正确）")
    add("")
    add(f"- behavior_accuracy_auto：{_fmt_rate(answer_auto['behavior_accuracy_auto'])}")
    add(f"- answer_completeness（字符串级弱代理）：{_fmt_rate(answer_auto['answer_completeness'])}")
    add(f"- false_abstention_rate：{_fmt_rate(answer_auto['false_abstention_rate'])}")
    add(f"- abstention_rate_on_unanswerable：{_fmt_rate(answer_auto['abstention_rate_on_unanswerable'])}")
    add(f"- unsupported_answer_rate：{_fmt_rate(answer_auto['unsupported_answer_rate'])}")
    add(f"- claim_support_rate（自动）：n/a（只能人工标注）")
    add("")

    add("### 人工（来自人审 CSV）")
    add("")
    if review["available"]:
        progress = review["progress"]
        quality = review["semantic_quality"]
        add(f"- 审核进度：{progress['status_counts'].get('reviewed', 0)} reviewed / "
            f"{progress['not_evaluated']} 未审 / {progress['needs_revision']} 待修订，"
            f"共 {progress['total']} 条记录（分母 = 人审表记录）")
        coverage = review["coverage"]
        add(f"- 覆盖：{coverage['n_review_records']} 条人审 / {coverage['n_snapshot_cases']} 条执行记录；"
            f"未覆盖题 {len(coverage['snapshot_cases_without_review'])} 个")
        for field in ("claim_support", "answer_completeness", "refusal_correctness"):
            block = quality[field]
            add(f"- {field}：{_fmt_rate(block)}（可判定 {block['n_decidable']}，"
                f"uncertain/not_applicable 不进分母）")
    else:
        add(f"- {review['reason']}")
    add("")

    add("## 7. 失败分层与代表样本")
    add("")
    counts = diagnostics["counts_by_primary"]
    add(f"- engineering={counts['engineering']}，retrieval={counts['retrieval']}，"
        f"citation={counts['citation']}，semantic={counts['semantic']}，"
        f"none={counts['none']}，not_evaluated={counts['not_evaluated']}")
    for layer in ("engineering", "retrieval", "citation", "semantic"):
        block = diagnostics["layers"][layer]
        if block["sample_count"]:
            samples = ", ".join(
                item["case_id"] for item in block["representative_samples"]
            )
            add(f"- {layer}（{block['sample_count']} 例，代表样本 ≤5）：{samples or '—'}")
    add(f"- not_evaluated（{counts['not_evaluated']} 例）：未审核 / 未执行检查，"
        "不默认成功也不默认失败")
    add("")

    add("## 8. Token、调用次数与费用")
    add("")
    add(f"- 已记录用量：{json.dumps(cost.get('known_usage') or {}, ensure_ascii=False)}")
    if cost.get("estimated_cost_cny") is not None:
        add(f"- 估算费用：{cost['estimated_cost_cny']} CNY（estimate_only，"
            "按运行时单价估算，实际账单以 Provider 为准）")
    else:
        add("- 估算费用：n/a（快照未携带价格配置）")
    add("")

    add("## 9. 限制与结果解释边界")
    add("")
    for item in report["limitations"]:
        add(f"- {item}")
    add("")

    return "\n".join(lines)


def write_report(report: dict, output_dir: str | Path) -> tuple[Path, Path]:
    """把派生报告写成 JSON + Markdown，文件名带 run id，不覆盖任何快照。"""

    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)

    base = f"agent_quality_{report['meta']['evaluation_run_id']}"
    json_path = directory / f"{base}.report.json"
    md_path = directory / f"{base}.report.md"

    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    md_path.write_text(render_markdown(report), encoding="utf-8")

    return json_path, md_path
