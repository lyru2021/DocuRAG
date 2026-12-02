"""P0-4 M3：确定性的失败分层诊断。

优先级 ``engineering > retrieval > citation > semantic > none``。
与"短路分类器"不同，这里**先独立检查每一个适用层**，记下所有已确认的失败原因，
再按优先级挑唯一的 ``primary_failure_layer``。高优先级失败因此不会掩盖次要问题。

三条不可让渡的口径：

1. **工程失败短路**：``llm_*`` / ``budget_exceeded`` / ``planning_failed`` 之后
   检索、引用、回答阶段根本没执行。残留字段只记为 ``observations``，
   绝不判成业务失败（判定函数直接复用 M2 的 ``is_engineering_failure``）。
2. **检索只看证据**：依据是 M1 的 ``expected_evidence`` 与运行时解析出的
   ``expected_chunk_ids`` + 实际 ``evidence``；不由"答案对不对"反推。
3. **语义只认人工审核**：M2 的 ``answer_completeness`` 是字符串级弱代理，
   **不**在这里当语义失败判据。未审核 / 有争议 / 字段为 None 一律
   ``not_evaluated``；``none`` 只表示所有适用且必需的检查都通过。

输出只含计数、ID 与记录引用，不含论文正文、答案原文、密钥或模型内部推理。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from enum import Enum
from typing import Sequence

from app.evaluation.agent_quality.metrics import (
    CaseRun,
    citation_validity,
    evidence_recall,
    is_engineering_failure,
    quote_verified_rate,
    tool_success_rate,
)
from app.evaluation.agent_quality.schema import QuestionCase, ReviewStatus

# 前四项是失败层，按优先级排序；后两项是状态，不是失败层。
FAILURE_LAYERS = ("engineering", "retrieval", "citation", "semantic")
PRIMARY_VALUES = (*FAILURE_LAYERS, "none", "not_evaluated")

MAX_REPRESENTATIVE_SAMPLES = 5

SELECTION_RULE = "按 case_id 升序、失败原因代码升序排序后取前 5；不随机、不依赖输入顺序。"

LIMITATIONS = (
    "语义层只使用人工审核结果，未审核样本记为 not_evaluated；",
    "none 仅表示适用且必需的检查全部通过，不代表 Agent 具备普遍正确性；",
    "摘要只含计数与记录引用，不含论文正文、答案原文、密钥或模型内部推理；",
    "not_evaluated 是状态占位，不是失败层，聚合时单列。",
)


class CheckState(str, Enum):
    """某一层的检查是否执行过。未执行 ≠ 失败，也 ≠ 通过。"""

    EXECUTED = "executed"
    NOT_EXECUTED = "not_executed"
    NOT_APPLICABLE = "not_applicable"


@dataclass(frozen=True)
class StageExecution:
    """由主脚本按端点填充。不传时全部视为已执行。

    ``/agent/research`` 没有逐工具耗时，可在 M5 里把相应检查标成
    ``NOT_APPLICABLE``——这是"不适用"，不是"没跑"。
    """

    retrieval: CheckState = CheckState.EXECUTED
    citation: CheckState = CheckState.EXECUTED
    semantic: CheckState = CheckState.EXECUTED


@dataclass(frozen=True)
class HumanReview:
    """M4 人审产物的最小投影，也是建议给 M4 的输出契约。

    字段为 ``None`` 表示"标注者没填"，不是"否"。``status`` 复用 M1 的
    ``ReviewStatus``，不另立枚举，避免两套状态漂移。
    """

    case_id: str
    status: ReviewStatus = ReviewStatus.UNREVIEWED
    claim_support: bool | None = None
    answer_completeness: bool | None = None
    behavior_correct: bool | None = None
    source_reference: str | None = None
    reviewer: str | None = None


@dataclass(frozen=True)
class DiagnosticInput:
    """单样本输入：M1 题目 + M2 运行 + 人审 + 阶段状态 + 回答里声明引用的文档。"""

    case: QuestionCase
    run: CaseRun
    review: HumanReview | None = None
    stages: StageExecution | None = None
    cited_document_ids: tuple[int, ...] = ()


_SEMANTIC_REASON_BY_FIELD = {
    "claim_support": "semantic_unsupported_claim",
    "answer_completeness": "semantic_incomplete_answer",
    "behavior_correct": "semantic_wrong_behavior",
}


def _conclusion_present(run: CaseRun) -> bool:
    """是否存在需要引用支撑的结论。拒答不算。"""

    return bool(run.answer) and not run.auto_abstained


def _add(
    layer_reasons: dict[str, list[str]],
    reason_evidence: dict[str, list[str]],
    layer: str,
    code: str,
    lines: Sequence[str],
) -> None:
    if code not in layer_reasons[layer]:
        layer_reasons[layer].append(code)

    bucket = reason_evidence.setdefault(code, [])

    for line in lines:
        if line not in bucket:
            bucket.append(line)


def _visible_observations(case: QuestionCase, run: CaseRun) -> list[str]:
    """工程失败时残留的可见异常。

    这些字段来自未执行的阶段，只作观察记录，不进入 ``failure_reasons``。
    """

    found: list[str] = []
    audit = run.citation_audit

    if audit is not None and (audit.unsupported > 0 or audit.page_mismatched > 0):
        found.append("visible_citation_audit_unsupported")

    if run.answer:
        found.append("visible_answer_present")

    if run.evidence:
        found.append("visible_evidence_present")
    elif run.expected_chunk_ids:
        found.append("visible_no_evidence")

    if run.verification is not None:
        found.append("visible_verification_present")

    if case.question_id != run.question_id:
        found.append("visible_case_id_mismatch")

    return sorted(set(found))


def diagnose(item: DiagnosticInput) -> dict:
    """对单个样本做分层诊断，返回可 JSON 序列化的 dict。"""

    case, run = item.case, item.run
    review = item.review
    stages = item.stages or StageExecution()
    case_id = case.question_id

    layer_reasons: dict[str, list[str]] = {layer: [] for layer in FAILURE_LAYERS}
    reason_evidence: dict[str, list[str]] = {}
    not_evaluated: list[str] = []
    observations: list[str] = []
    layer_checks: dict[str, str] = {
        layer: "not_applicable" for layer in FAILURE_LAYERS
    }

    conclusion = _conclusion_present(run)

    # ------------------------------------------------------------------
    # engineering：命中即短路，后续阶段一律记为 not_executed。
    # ------------------------------------------------------------------
    if is_engineering_failure(run.status, run.error_type):
        success = tool_success_rate(run)
        _add(
            layer_reasons,
            reason_evidence,
            "engineering",
            "engineering_failure",
            [
                f"status={run.status}",
                f"error_type={run.error_type}",
                f"tool_success_rate={success}",
                f"llm_calls={run.llm_calls}",
            ],
        )
        observations = _visible_observations(case, run)
        layer_checks["engineering"] = "failed"

        for layer in FAILURE_LAYERS[1:]:
            layer_checks[layer] = "not_executed"

        return _result(
            case=case,
            run=run,
            review=review,
            stages=stages,
            layer_reasons=layer_reasons,
            reason_evidence=reason_evidence,
            not_evaluated=not_evaluated,
            observations=observations,
            layer_checks=layer_checks,
            primary="engineering",
            evaluation_status="evaluated",
            record_reference=f"runs[]#case_id={case_id}",
        )

    layer_checks["engineering"] = "not_applicable"

    # ------------------------------------------------------------------
    # retrieval：只看标准证据与召回结果，不看回答。
    # ------------------------------------------------------------------
    if stages.retrieval is CheckState.NOT_EXECUTED:
        layer_checks["retrieval"] = "not_evaluated"
        not_evaluated.append("retrieval_not_executed")
    elif stages.retrieval is CheckState.NOT_APPLICABLE:
        layer_checks["retrieval"] = "not_applicable"
    elif not case.expected_evidence:
        # 无答案题没有标准证据，不能因为"没召回"就算检索失败。
        layer_checks["retrieval"] = "not_applicable"
    elif not run.expected_chunk_ids:
        layer_checks["retrieval"] = "not_evaluated"
        not_evaluated.append("retrieval_anchors_unresolved")
    elif len(run.expected_chunk_ids) < len(case.expected_evidence):
        layer_checks["retrieval"] = "not_evaluated"
        not_evaluated.append("retrieval_anchors_partially_resolved")
    else:
        recall = evidence_recall(run)

        if recall is None:
            layer_checks["retrieval"] = "not_evaluated"
            not_evaluated.append("retrieval_recall_unavailable")
        elif recall < 1.0:
            returned = {evidence.chunk_id for evidence in run.evidence}
            hits = sum(
                1 for chunk_id in run.expected_chunk_ids if chunk_id in returned
            )
            layer_checks["retrieval"] = "failed"
            _add(
                layer_reasons,
                reason_evidence,
                "retrieval",
                "retrieval_missed_anchor",
                [
                    f"evidence_recall={hits}/{len(run.expected_chunk_ids)}",
                    f"expected_anchors={len(case.expected_evidence)}",
                    f"returned_unique_chunks={len(returned)}",
                ],
            )
        else:
            layer_checks["retrieval"] = "passed"

    # ------------------------------------------------------------------
    # citation：四类区分——无引用 / 错误引用 / 来源冲突 / 引用不完整。
    # ------------------------------------------------------------------
    if stages.citation is CheckState.NOT_EXECUTED:
        layer_checks["citation"] = "not_evaluated"
        not_evaluated.append("citation_not_executed")
    elif stages.citation is CheckState.NOT_APPLICABLE:
        layer_checks["citation"] = "not_applicable"
    elif run.citation_audit is None and run.verification is None:
        layer_checks["citation"] = "not_evaluated"
        not_evaluated.append("citation_audit_missing")
    else:
        audit = run.citation_audit
        validity = citation_validity(run)

        if audit is not None:
            if audit.total_claims == 0 and conclusion:
                _add(
                    layer_reasons,
                    reason_evidence,
                    "citation",
                    "citation_no_citation",
                    ["citation_audit.total_claims=0; answer_present=true"],
                )

            if audit.unsupported > 0:
                _add(
                    layer_reasons,
                    reason_evidence,
                    "citation",
                    "citation_wrong_source",
                    [
                        f"citation_audit.unsupported={audit.unsupported}",
                        f"total_claims={audit.total_claims}",
                        f"citation_validity={validity}",
                    ],
                )

            if audit.page_mismatched > 0:
                _add(
                    layer_reasons,
                    reason_evidence,
                    "citation",
                    "citation_wrong_source",
                    [
                        f"citation_audit.page_mismatched={audit.page_mismatched}",
                        f"total_claims={audit.total_claims}",
                    ],
                )

            # 兜底：supported 少于总 claim 但没有具体失败分类时，算"引用不完整"。
            if (
                validity is not None
                and validity < 1.0
                and audit.unsupported == 0
                and audit.page_mismatched == 0
            ):
                _add(
                    layer_reasons,
                    reason_evidence,
                    "citation",
                    "citation_incomplete",
                    [f"citation_validity={validity}; no explicit failure bucket"],
                )

        cited = sorted(set(item.cited_document_ids))
        targets = sorted(case.targets)
        off_target = sorted(set(cited) - set(targets))

        if off_target:
            _add(
                layer_reasons,
                reason_evidence,
                "citation",
                "citation_source_conflict",
                [
                    "cited_document_ids={}; targets={}; off_target={}".format(
                        cited, targets, off_target
                    )
                ],
            )

        if run.verification is not None:
            unverifiable = (
                run.verification.evidence_not_found + run.verification.quote_mismatch
            )

            if unverifiable > 0:
                _add(
                    layer_reasons,
                    reason_evidence,
                    "citation",
                    "citation_incomplete",
                    [
                        f"verification.evidence_not_found={run.verification.evidence_not_found}",
                        f"verification.quote_mismatch={run.verification.quote_mismatch}",
                        f"quote_verified_rate={quote_verified_rate(run)}",
                    ],
                )

        # 跨论文题只引用了其中一篇：来源没错，但覆盖不完整。
        if len(targets) > 1 and cited and len(cited) < len(targets):
            _add(
                layer_reasons,
                reason_evidence,
                "citation",
                "citation_incomplete",
                [f"cited_document_ids={cited}", f"targets={targets}"],
            )

        layer_checks["citation"] = (
            "failed" if layer_reasons["citation"] else "passed"
        )

    # ------------------------------------------------------------------
    # semantic：只使用实际存在的人工审核结果。
    # ------------------------------------------------------------------
    if stages.semantic is CheckState.NOT_EXECUTED:
        layer_checks["semantic"] = "not_evaluated"
        not_evaluated.append("semantic_not_executed")
    elif stages.semantic is CheckState.NOT_APPLICABLE:
        layer_checks["semantic"] = "not_applicable"
    elif review is None or review.status is not ReviewStatus.REVIEWED:
        layer_checks["semantic"] = "not_evaluated"
        not_evaluated.append(
            "semantic_disputed"
            if review is not None and review.status is ReviewStatus.DISPUTED
            else "semantic_missing_review"
        )
    else:
        # 行为判对所有题都必需；claim 只对有结论的作答适用；
        # 完整性只在题集声明了要点时适用。abstain 题不凭空造语义检查。
        required = ["behavior_correct"]

        if case.expected_behavior != "abstain" and conclusion:
            required.append("claim_support")

        if case.reference_answer_points:
            required.append("answer_completeness")

        missing = [name for name in required if getattr(review, name) is None]

        if missing:
            layer_checks["semantic"] = "not_evaluated"
            not_evaluated.extend(
                f"semantic_missing_field:{name}" for name in missing
            )
        else:
            source = review.source_reference or "n/a"

            for name in required:
                if getattr(review, name) is False:
                    _add(
                        layer_reasons,
                        reason_evidence,
                        "semantic",
                        _SEMANTIC_REASON_BY_FIELD[name],
                        [f"human_review.{name}=false; source={source}"],
                    )

            layer_checks["semantic"] = (
                "failed" if layer_reasons["semantic"] else "passed"
            )

    # ------------------------------------------------------------------
    # 唯一定级
    # ------------------------------------------------------------------
    failed = [layer for layer in FAILURE_LAYERS if layer_reasons[layer]]
    unique_not_evaluated = sorted(set(not_evaluated))

    if failed:
        primary = failed[0]  # FAILURE_LAYERS 已按优先级排序
        evaluation_status = "partial" if unique_not_evaluated else "evaluated"
    elif unique_not_evaluated:
        primary = "not_evaluated"
        evaluation_status = "not_evaluated"
    else:
        primary = "none"
        evaluation_status = "evaluated"

    if primary == "semantic" and review is not None and review.source_reference:
        record_reference = review.source_reference
    else:
        record_reference = f"runs[]#case_id={case_id}"

    return _result(
        case=case,
        run=run,
        review=review,
        stages=stages,
        layer_reasons=layer_reasons,
        reason_evidence=reason_evidence,
        not_evaluated=unique_not_evaluated,
        observations=observations,
        layer_checks=layer_checks,
        primary=primary,
        evaluation_status=evaluation_status,
        record_reference=record_reference,
    )


def _result(
    *,
    case: QuestionCase,
    run: CaseRun,
    review: HumanReview | None,
    stages: StageExecution,
    layer_reasons: dict[str, list[str]],
    reason_evidence: dict[str, list[str]],
    not_evaluated: list[str],
    observations: list[str],
    layer_checks: dict[str, str],
    primary: str,
    evaluation_status: str,
    record_reference: str,
) -> dict:
    """统一构造输出，所有集合字段排序，保证两次调用字节一致。"""

    for layer in layer_reasons:
        layer_reasons[layer] = sorted(set(layer_reasons[layer]))

    failure_reasons = sorted(
        {code for codes in layer_reasons.values() for code in codes}
    )
    reason_evidence = {
        code: sorted(lines)
        for code, lines in sorted(reason_evidence.items())
        if code in failure_reasons
    }

    return {
        "case_id": case.question_id,
        "category": case.category.value,
        "endpoint": case.endpoint,
        "expected_behavior": case.expected_behavior.value,
        "primary_failure_layer": primary,
        "evaluation_status": evaluation_status,
        "failure_reasons": failure_reasons,
        "not_evaluated_reasons": sorted(set(not_evaluated)),
        "observations": sorted(set(observations)),
        "layer_reasons": dict(sorted(layer_reasons.items())),
        "layer_checks": dict(sorted(layer_checks.items())),
        "reason_evidence": reason_evidence,
        "stage_states": {
            "retrieval": stages.retrieval.value,
            "citation": stages.citation.value,
            "semantic": stages.semantic.value,
        },
        "record_reference": record_reference,
        "human_review_reference": (
            review.source_reference if review is not None else None
        ),
    }


def diagnose_all(inputs: Sequence[DiagnosticInput]) -> list[dict]:
    """批量诊断，输出按 ``case_id`` 排序，与输入顺序无关。"""

    return sorted(
        (diagnose(item) for item in inputs),
        key=lambda result: result["case_id"],
    )


def summarize_diagnostics(diagnoses: Sequence[dict]) -> dict:
    """按主层级聚合，并给出稳定选出的代表样本。

    只输出摘要：计数、原因代码分布、记录引用。不输出论文正文、答案原文、
    密钥或模型内部推理。
    """

    ordered = sorted(
        diagnoses,
        key=lambda item: (item["case_id"], tuple(item["failure_reasons"])),
    )

    counts = {value: 0 for value in PRIMARY_VALUES}
    groups: dict[str, list[dict]] = {value: [] for value in PRIMARY_VALUES}

    for item in ordered:
        primary = item["primary_failure_layer"]
        counts[primary] += 1
        groups[primary].append(item)

    layers: dict[str, dict] = {}

    for value in PRIMARY_VALUES:
        group = groups[value]
        primary_reasons: Counter[str] = Counter()
        all_reasons: Counter[str] = Counter()
        samples: list[dict] = []

        for item in group:
            primary_reasons.update(item["layer_reasons"].get(value, []))
            all_reasons.update(item["failure_reasons"])

        for item in group[:MAX_REPRESENTATIVE_SAMPLES]:
            codes = item["layer_reasons"].get(value, [])
            audit_evidence = [
                line
                for code in codes
                for line in item["reason_evidence"].get(code, [])
            ]

            if not audit_evidence:
                audit_evidence = [
                    f"primary={value}; evaluation_status={item['evaluation_status']}",
                    f"not_evaluated_reasons={item['not_evaluated_reasons']}",
                ]

            samples.append(
                {
                    "case_id": item["case_id"],
                    "category": item["category"],
                    "primary_failure_layer": item["primary_failure_layer"],
                    "primary_reason_codes": codes,
                    "failure_reason_codes": item["failure_reasons"],
                    "audit_evidence": audit_evidence,
                    "record_reference": item["record_reference"],
                }
            )

        layers[value] = {
            "sample_count": len(group),
            "primary_reason_distribution": dict(sorted(primary_reasons.items())),
            "all_reason_distribution": dict(sorted(all_reasons.items())),
            "representative_samples": samples,
            "selection_rule": SELECTION_RULE,
        }

    return {
        "n_cases": len(ordered),
        "counts_by_primary": counts,
        "failure_layers": list(FAILURE_LAYERS),
        "layers": layers,
        "selection_rule": SELECTION_RULE,
        "deterministic": True,
        "limitations": list(LIMITATIONS),
    }
