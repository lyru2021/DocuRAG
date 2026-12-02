"""P0-4 四层指标：检索、引用、回答（自动部分）、工程。

三条口径约束写死在代码里，不靠报告层自觉：

1. **分层**——检索没召回（``retrieval``）、引文定位不上（``citation``）、
   引文可定位但不支持陈述（``semantic``，人工）是三种失败，
   这里只算前两层，拒绝合并成一个"准确率"。
2. **工程失败不进业务分母**——``llm_timeout`` 不是"检索差"也不是"引用差"。
   业务指标一律在 ``n_evaluable`` 上算；工程指标单独统计全部请求（``n_runs``）。
3. **空样本给 null**——0/0 返回 ``None``，报告里写 ``n/a``。
   ``n < MIN_REPORTABLE_N`` 的比率标记 ``reportable=False``，只报计数。

所有函数都是纯函数：输入 ``CaseRun``，不连库、不调模型、不读文件。
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from statistics import mean
from typing import Sequence

# 少于 10 个样本不报百分比（1/1=100% 没有信息量）。
MIN_REPORTABLE_N = 10

# 工程失败：模型/管线本身挂了，与检索、引用、语义对错无关。
ENGINEERING_STATUSES = frozenset(
    {
        "llm_error",
        "llm_timeout",
        "llm_rate_limited",
        "llm_auth_error",
        "llm_incomplete",
        "llm_protocol_error",
        "budget_exceeded",
        # 补充（方案 3.5 未列）：规划阶段失败同样是模型路径挂了，
        # 若计入业务分母，会把一次 503 说成"拒答能力差"。
        "planning_failed",
    }
)

RETRIEVAL_TOOL_NAMES = frozenset({"search_papers", "search_chunks", "get_evidence"})

STOPWORDS = frozenset(
    {"and", "the", "for", "with", "from", "that", "this", "are", "was", "not", "but"}
)

_NUMBER_TOKEN = re.compile(r"\d+(?:\.\d+)?%?")
_WORD_TOKEN = re.compile(r"[a-z][a-z0-9\-]{2,}")


@dataclass(frozen=True)
class EvidenceItem:
    """响应 ``evidence[]`` 的最小投影，只保留定位所需字段。"""

    document_id: int
    chunk_id: int
    page_start: int = 1
    page_end: int = 1


@dataclass(frozen=True)
class ToolCall:
    """响应 ``tools[]`` 的最小投影。"""

    name: str
    status: str
    elapsed_ms: float | None = None
    error_type: str | None = None


@dataclass(frozen=True)
class CitationAuditRecord:
    """``/agent/query`` 的 ``citation_audit``，平铺成计数。"""

    total_claims: int = 0
    supported: int = 0
    unsupported: int = 0
    page_mismatched: int = 0
    has_any_citation: bool = False


@dataclass(frozen=True)
class VerificationRecord:
    """``/agent/research`` 的逐字核验分布（四类互斥）。"""

    quote_verified: int = 0
    page_mismatch: int = 0
    quote_mismatch: int = 0
    evidence_not_found: int = 0


@dataclass(frozen=True)
class CaseRun:
    """一次评估运行的单题结果。

    ``expected_chunk_ids`` 由 ``anchors`` 在**运行前**解析得到并注入，
    指标层不再回查数据库——这样重算指标（``--recompute-from``）不需要连库。
    """

    question_id: str
    category: str
    expected_behavior: str
    status: str | None = None
    error_type: str | None = None
    answer: str | None = None
    expected_chunk_ids: tuple[int, ...] = ()
    evidence: tuple[EvidenceItem, ...] = ()
    citation_audit: CitationAuditRecord | None = None
    verification: VerificationRecord | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    latency_ms: float = 0.0
    auto_abstained: bool = False
    reference_answer_points: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def is_engineering_failure(status: str | None, error_type: str | None = None) -> bool:
    """判断一次运行是否属于工程失败。

    ``llm_*`` 前缀兜住未来新增的模型错误码；显式枚举兜住语义化的状态名。
    ``error_type`` 目前只做保留参数：仅有 ``error_type`` 而无失败 ``status``
    时不应擅自归类，否则会掩盖真实的状态缺失。
    """

    if status is None:
        return False

    return status in ENGINEERING_STATUSES or status.startswith("llm_")


def percentile(values: Sequence[float], q: float) -> float | None:
    """nearest-rank 分位数，不插值。

    取真实观测值而不是插值：p95 的意义是"最慢那批请求有多慢"，
    插值会把尾延迟抹平（10 个样本时 95 分位会变成 9.55 而不是 30）。
    """

    if not 0 < q <= 100:
        raise ValueError("q must be in (0, 100]")

    if not values:
        return None

    ordered = sorted(values)
    rank = math.ceil(q / 100 * len(ordered))
    return ordered[max(rank, 1) - 1]


def _rate(numerator: int, denominator: int) -> dict:
    """统一的比率结构：分母为 0 时 ``rate`` 为 None，不写 0.0。"""

    return {
        "numerator": numerator,
        "denominator": denominator,
        "rate": (numerator / denominator) if denominator else None,
        "reportable": denominator >= MIN_REPORTABLE_N,
    }


def _mean_or_none(values: Sequence[float]) -> float | None:
    return mean(values) if values else None


def _normalize(text: str) -> str:
    return " ".join(text.lower().split())


def _key_tokens(point: str) -> tuple[str, ...]:
    """从要点里抽出可核对的硬 token：数字与英文术语。

    中文不拆词——没有分词器时拆出来的 2-gram 全是噪声；
    中文要点靠"整条子串"回退匹配。
    """

    normalized = _normalize(point)
    tokens = [
        *_NUMBER_TOKEN.findall(normalized),
        *(
            word
            for word in _WORD_TOKEN.findall(normalized)
            if word not in STOPWORDS
        ),
    ]

    # 去重但保序，避免 dict/set 顺序影响可复现性。
    seen: set[str] = set()
    ordered: list[str] = []

    for token in tokens:
        if token not in seen:
            seen.add(token)
            ordered.append(token)

    return tuple(ordered)


def _contains_token(token: str, text: str) -> bool:
    """带边界的子串匹配：``4.2`` 不得命中 ``4.25``，``eer`` 不得命中 ``steering``。"""

    if token[0].isdigit():
        pattern = rf"(?<![\d.]){re.escape(token)}(?!\d)"
    else:
        pattern = rf"(?<![a-z0-9\-]){re.escape(token)}(?![a-z0-9\-])"

    return re.search(pattern, text) is not None


def _point_covered(point: str, answer: str) -> bool:
    normalized_answer = _normalize(answer)
    tokens = _key_tokens(point)

    if tokens:
        return all(_contains_token(token, normalized_answer) for token in tokens)

    return _normalize(point) in normalized_answer


# ---------------------------------------------------------------------------
# 检索层
# ---------------------------------------------------------------------------


def evidence_recall(run: CaseRun) -> float | None:
    """命中锚点数 / 预期锚点数。无锚点的题返回 None，不进分母。"""

    if not run.expected_chunk_ids:
        return None

    returned = {item.chunk_id for item in run.evidence}
    hits = sum(1 for chunk_id in run.expected_chunk_ids if chunk_id in returned)

    return hits / len(run.expected_chunk_ids)


def evidence_hit(run: CaseRun) -> int | None:
    """全部预期锚点都被召回记 1，否则 0。无锚点题返回 None。"""

    recall = evidence_recall(run)

    if recall is None:
        return None

    return int(recall == 1.0)


def retrieval_latency_ms(run: CaseRun) -> float | None:
    """该题检索类工具耗时之和；只计成功调用，避免把超时算成延迟。"""

    elapsed = [
        call.elapsed_ms
        for call in run.tool_calls
        if call.name in RETRIEVAL_TOOL_NAMES
        and call.status == "success"
        and call.elapsed_ms is not None
    ]

    return sum(elapsed) if elapsed else None


# ---------------------------------------------------------------------------
# 引用层
# ---------------------------------------------------------------------------


def citation_validity(run: CaseRun) -> float | None:
    """``supported / total_claims``。没有引用时是 None，不是 0。"""

    audit = run.citation_audit

    if audit is None or audit.total_claims <= 0:
        return None

    return audit.supported / audit.total_claims


def quote_verified_rate(run: CaseRun) -> float | None:
    """``/agent/research`` 的逐字核验通过率；四类互斥，分母为四类之和。"""

    record = run.verification

    if record is None:
        return None

    total = (
        record.quote_verified
        + record.page_mismatch
        + record.quote_mismatch
        + record.evidence_not_found
    )

    if total <= 0:
        return None

    return record.quote_verified / total


# ---------------------------------------------------------------------------
# 回答层（自动部分）
# ---------------------------------------------------------------------------


def answer_completeness(run: CaseRun) -> float | None:
    """字符串级要点覆盖率——**弱代理**，不代表语义完整。

    要点里的数字与英文术语必须都出现才算覆盖；没有要点的题返回 None。
    这是"至少提到了关键事实"的下界，不能当作答案质量结论。
    """

    points = [point for point in run.reference_answer_points if point.strip()]

    if not points:
        return None

    if not run.answer:
        return 0.0

    covered = sum(1 for point in points if _point_covered(point, run.answer))
    return covered / len(points)


def auto_behavior_correct(run: CaseRun) -> int | None:
    """按 ``expected_behavior`` 判对，**仅** 覆盖 answer / abstain 两类。

    ``partial_answer_with_correction`` 与 ``surface_conflict`` 需要判断
    "是否明确拒绝了伪造前提 / 是否指出不可比"，关键词判定会把措辞差异判成错，
    因此这里返回 None，交给人工列（M4）。
    """

    if is_engineering_failure(run.status, run.error_type):
        return None

    if run.expected_behavior == "answer":
        return int(not run.auto_abstained)

    if run.expected_behavior == "abstain":
        return int(run.auto_abstained)

    return None


def unsupported_answer(run: CaseRun) -> int | None:
    """有结论但引用不全（含零引用）记 1；拒答与失败不计入。"""

    audit = run.citation_audit

    if audit is None:
        return None

    if run.auto_abstained or not run.answer:
        return None

    if audit.total_claims <= 0:
        return 1

    return int(audit.supported < audit.total_claims)


def tool_success_rate(run: CaseRun) -> float | None:
    if not run.tool_calls:
        return None

    success = sum(1 for call in run.tool_calls if call.status == "success")
    return success / len(run.tool_calls)


# ---------------------------------------------------------------------------
# 聚合
# ---------------------------------------------------------------------------


def aggregate_retrieval(runs: Sequence[CaseRun]) -> dict:
    with_anchors = [run for run in runs if run.expected_chunk_ids]
    recalls = [
        recall
        for recall in (evidence_recall(run) for run in with_anchors)
        if recall is not None
    ]
    hits = [
        hit
        for hit in (evidence_hit(run) for run in with_anchors)
        if hit is not None
    ]

    anchors_expected = sum(len(run.expected_chunk_ids) for run in with_anchors)
    anchors_hit = 0

    for run in with_anchors:
        returned = {item.chunk_id for item in run.evidence}
        anchors_hit += sum(1 for chunk_id in run.expected_chunk_ids if chunk_id in returned)

    latencies = [
        value
        for value in (retrieval_latency_ms(run) for run in runs)
        if value is not None
    ]

    return {
        "questions": len(runs),
        "questions_with_anchors": len(with_anchors),
        "anchors_expected": anchors_expected,
        "anchors_hit": anchors_hit,
        "evidence_recall_macro": _mean_or_none(recalls),
        "evidence_recall_micro": (
            anchors_hit / anchors_expected if anchors_expected else None
        ),
        "evidence_hit_rate": _mean_or_none(hits),
        "evidence_count_mean": _mean_or_none([len(run.evidence) for run in runs]),
        "unique_chunk_count_mean": _mean_or_none(
            [len({(item.document_id, item.chunk_id) for item in run.evidence}) for run in runs]
        ),
        "retrieval_latency_p50_ms": percentile(latencies, 50),
        "retrieval_latency_p95_ms": percentile(latencies, 95),
        "reportable": len(with_anchors) >= MIN_REPORTABLE_N,
    }


def aggregate_citation(runs: Sequence[CaseRun]) -> dict:
    audited = [run.citation_audit for run in runs if run.citation_audit is not None]

    total = sum(audit.total_claims for audit in audited)
    supported = sum(audit.supported for audit in audited)
    unsupported = sum(audit.unsupported for audit in audited)
    page_mismatched = sum(audit.page_mismatched for audit in audited)

    verification = VerificationRecord(
        quote_verified=sum(
            run.verification.quote_verified for run in runs if run.verification
        ),
        page_mismatch=sum(
            run.verification.page_mismatch for run in runs if run.verification
        ),
        quote_mismatch=sum(
            run.verification.quote_mismatch for run in runs if run.verification
        ),
        evidence_not_found=sum(
            run.verification.evidence_not_found for run in runs if run.verification
        ),
    )
    verification_total = (
        verification.quote_verified
        + verification.page_mismatch
        + verification.quote_mismatch
        + verification.evidence_not_found
    )

    return {
        "answers_with_audit": len(audited),
        "answers_with_citations": sum(1 for audit in audited if audit.has_any_citation),
        "total_claims": total,
        "supported_claims": supported,
        "unsupported_claims": unsupported,
        "page_mismatched_claims": page_mismatched,
        "citation_validity": _rate(supported, total),
        # 定位成功但页码错，与"定位失败"分开：前者是页码问题，后者是编造来源。
        "citation_source_accuracy": _rate(total - unsupported, total),
        "page_accuracy": _rate(total - page_mismatched, total),
        "verification": {
            "quote_verified": verification.quote_verified,
            "page_mismatch": verification.page_mismatch,
            "quote_mismatch": verification.quote_mismatch,
            "evidence_not_found": verification.evidence_not_found,
            "quote_verified_rate": _rate(verification.quote_verified, verification_total),
        },
    }


def aggregate_answer_auto(runs: Sequence[CaseRun]) -> dict:
    completeness = [
        value
        for value in (answer_completeness(run) for run in runs)
        if value is not None
    ]

    scored = [
        value
        for value in (auto_behavior_correct(run) for run in runs)
        if value is not None
    ]

    expected_answer = [run for run in runs if run.expected_behavior == "answer"]
    expected_abstain = [run for run in runs if run.expected_behavior == "abstain"]

    unsupported = [
        value
        for value in (unsupported_answer(run) for run in runs)
        if value is not None
    ]

    by_behavior: dict[str, dict] = {}

    for run in runs:
        block = by_behavior.setdefault(
            run.expected_behavior,
            {"questions": 0, "auto_scored": 0, "auto_correct": 0},
        )
        block["questions"] += 1

        correct = auto_behavior_correct(run)

        if correct is not None:
            block["auto_scored"] += 1
            block["auto_correct"] += correct

    return {
        # 语义支持率只能人工标注，自动列恒为 null（方案 3.3）。
        "claim_support_rate": None,
        "answer_completeness": _rate(sum(completeness), len(completeness)),
        "behavior_accuracy_auto": _rate(sum(scored), len(scored)),
        "false_abstention_rate": _rate(
            sum(1 for run in expected_answer if run.auto_abstained),
            len(expected_answer),
        ),
        "abstention_rate_on_unanswerable": _rate(
            sum(1 for run in expected_abstain if run.auto_abstained),
            len(expected_abstain),
        ),
        "unsupported_answer_rate": _rate(sum(unsupported), len(unsupported)),
        "by_expected_behavior": by_behavior,
    }


def aggregate_engineering(runs: Sequence[CaseRun]) -> dict:
    engineering_failures = [
        run for run in runs if is_engineering_failure(run.status, run.error_type)
    ]

    all_tool_calls = [call for run in runs for call in run.tool_calls]
    successes = sum(1 for call in all_tool_calls if call.status == "success")

    latencies = [run.latency_ms for run in runs if run.latency_ms > 0]
    total_tokens = sum(run.total_tokens for run in runs)

    return {
        "n_runs": len(runs),
        "n_evaluable": len(runs) - len(engineering_failures),
        "n_engineering_failure": len(engineering_failures),
        "tool_calls_total": len(all_tool_calls),
        "tool_calls_per_run": (len(all_tool_calls) / len(runs)) if runs else None,
        "tool_success_rate": _rate(successes, len(all_tool_calls)),
        "llm_calls_total": sum(run.llm_calls for run in runs),
        "llm_calls_per_run": (
            sum(run.llm_calls for run in runs) / len(runs) if runs else None
        ),
        "input_tokens_total": sum(run.input_tokens for run in runs),
        "output_tokens_total": sum(run.output_tokens for run in runs),
        "total_tokens": total_tokens,
        "total_tokens_per_run": (total_tokens / len(runs)) if runs else None,
        "latency_p50_ms": percentile(latencies, 50),
        "latency_p95_ms": percentile(latencies, 95),
        "status_counts": dict(
            sorted(Counter(run.status or "unknown" for run in runs).items())
        ),
        "error_type_counts": dict(
            sorted(
                Counter(
                    run.error_type for run in runs if run.error_type is not None
                ).items()
            )
        ),
    }


def aggregate_metrics(runs: Sequence[CaseRun]) -> dict:
    """四层汇总。业务指标只在可评估样本上算，工程指标统计全部请求。

    ``runs`` 应已按题目顺序传入；聚合本身不排序，保证两次调用结果一致。
    """

    evaluable = [
        run for run in runs if not is_engineering_failure(run.status, run.error_type)
    ]

    return {
        "n_runs": len(runs),
        "n_evaluable": len(evaluable),
        "retrieval": aggregate_retrieval(evaluable),
        "citation": aggregate_citation(evaluable),
        "answer_auto": aggregate_answer_auto(evaluable),
        "engineering": aggregate_engineering(runs),
    }
