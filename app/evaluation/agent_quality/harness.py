"""P0-4 M5：统一评估入口——dry-run / 真实评估（付费闸门 + 预算）/ recompute。

三种模式，安全性从结构上保证：

- ``run_dry_run``：**预检**。没有 runner 参数——结构上就不可能调用
  Provider。只做题集校验、参数检查、输出路径探测、题数预览，
  不产出任何看起来像质量指标的结果。
- ``run_real_evaluation``：必须 ``allow_paid_calls=True`` 且显式给
  provider / model，否则拒绝执行。``BudgetGuard`` 在题数 / token /
  LLM 调用 / 估算费用任一维度超限时停止，剩余题记 skipped。
  **每题执行完立即原子落盘**——单题失败、进程崩溃都不丢已完成结果。
  runner 异常记 ``llm_error``（工程失败），不中断整轮。
- ``recompute_from_snapshot``：只读快照。校验快照结构与数据集指纹、
  人审表绑定（run id + dataset sha），不调 Provider、不重跑 Agent、
  不改快照文件；派生报告写到新文件。

快照内容守三条：不存密钥、不存模型内部 reasoning、只存回答正文与
可审计的证据计数。费用只能是估算：known_usage 与 estimated_cost
分列并标注 estimate_only。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence

from app.evaluation.agent_quality.dataset import (
    category_counts,
    dataset_sha256,
    render_question,
)
from app.evaluation.agent_quality.human_review import (
    HumanReviewError,
    HumanReviewRecord,
    load_review_csv,
)
from app.evaluation.agent_quality.schema import (
    AgentQualityDataset,
    QuestionCase,
)

SNAPSHOT_VERSION = 1

# re-export：report.py 是快照→CaseRun 重建的属主，harness 转发以方便调用方。
from app.evaluation.agent_quality.report import (  # noqa: E402
    build_derived_report,
    runs_from_snapshot,
)

Runner = Callable[[QuestionCase, str], dict]


class EvaluationError(ValueError):
    """评估入口拒绝执行（未授权 / 配置缺失 / 快照不匹配）。

    ``problems`` 收集全部原因后一次抛出，调用方一次看全。
    """

    def __init__(self, problems: Sequence[str]):
        self.problems = list(problems)
        super().__init__(
            "evaluation refused:\n" + "\n".join(f"- {p}" for p in self.problems)
        )


@dataclass(frozen=True)
class EvaluationBudget:
    """预算上限。费用维度需要单价（每 1M tokens，CNY）才能估算。"""

    max_questions: int = 10
    max_total_tokens: int | None = None
    max_llm_calls: int | None = None
    max_estimated_cost_cny: float | None = None
    price_input_cny_per_1m: float | None = None
    price_output_cny_per_1m: float | None = None

    def limits(self) -> dict:
        return {
            "max_questions": self.max_questions,
            "max_total_tokens": self.max_total_tokens,
            "max_llm_calls": self.max_llm_calls,
            "max_estimated_cost_cny": self.max_estimated_cost_cny,
            "price_input_cny_per_1m": self.price_input_cny_per_1m,
            "price_output_cny_per_1m": self.price_output_cny_per_1m,
        }


@dataclass(frozen=True)
class RunConfig:
    dataset_path: str
    output_dir: str = "evaluation/results"
    provider: str | None = None
    model: str | None = None
    budget: EvaluationBudget = EvaluationBudget()
    allow_paid_calls: bool = False
    delay_seconds: float = 0.0


class BudgetGuard:
    """预算守卫：允许先检查、事后累计、超限即停。

    费用只能在**记录用量之后**判断（请求前无法预知 token 数），
    所以费用维度的含义是"发现超限后不再发下一题"，已发生的用量如实记录。
    """

    def __init__(self, budget: EvaluationBudget):
        self._budget = budget
        self._stop_reason: str | None = None
        self._n_cases = 0
        self._llm_calls = 0
        self._input_tokens = 0
        self._output_tokens = 0
        self._total_tokens = 0

    def allow_next(self, n_executed: int) -> str | None:
        """返回 None 表示允许执行下一题；否则返回拒绝原因代码。"""

        if self._stop_reason is not None:
            return self._stop_reason

        if n_executed >= self._budget.max_questions:
            return "max_questions"

        return None

    def record(self, record: dict) -> None:
        self._n_cases += 1
        self._llm_calls += record.get("llm_calls") or 0
        self._input_tokens += record.get("input_tokens") or 0
        self._output_tokens += record.get("output_tokens") or 0
        self._total_tokens += record.get("total_tokens") or 0

        if (
            self._budget.max_total_tokens is not None
            and self._total_tokens > self._budget.max_total_tokens
        ):
            self._stop_reason = "max_total_tokens"

        if (
            self._budget.max_llm_calls is not None
            and self._llm_calls > self._budget.max_llm_calls
        ):
            self._stop_reason = "max_llm_calls"

        if (
            self._budget.max_estimated_cost_cny is not None
            and self.estimated_cost_cny is not None
            and self.estimated_cost_cny > self._budget.max_estimated_cost_cny
        ):
            self._stop_reason = "max_estimated_cost_cny"

    def stop_reason(self) -> str | None:
        return self._stop_reason

    @property
    def estimated_cost_cny(self) -> float | None:
        if (
            self._budget.price_input_cny_per_1m is None
            or self._budget.price_output_cny_per_1m is None
        ):
            return None

        return (
            self._input_tokens / 1_000_000 * self._budget.price_input_cny_per_1m
            + self._output_tokens / 1_000_000 * self._budget.price_output_cny_per_1m
        )

    def usage(self) -> dict:
        return {
            "n_cases_recorded": self._n_cases,
            "llm_calls": self._llm_calls,
            "input_tokens": self._input_tokens,
            "output_tokens": self._output_tokens,
            "total_tokens": self._total_tokens,
        }

    def summary(self) -> dict:
        return {
            "limits": self._budget.limits(),
            "known_usage": self.usage(),
            "estimated_cost_cny": self.estimated_cost_cny,
            "stop_reason": self._stop_reason,
            "estimate_note": (
                "estimated_cost_cny 按运行时单价对已记录用量估算，"
                "非 Provider 实际账单；未配置单价时为 null。"
            ),
        }


def current_git_commit() -> str | None:
    """尽力获取当前 commit SHA；获取不到返回 None（不因此中断评估）。"""

    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None

    if result.returncode != 0:
        return None

    return result.stdout.strip() or None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# dry-run（预检）
# ---------------------------------------------------------------------------


def run_dry_run(dataset: AgentQualityDataset, config: RunConfig) -> dict:
    """预检：不调用 Provider（本函数连 runner 参数都没有），不产出质量指标。"""

    checks: list[dict] = []
    warnings: list[str] = []

    # 1. 题面渲染（占位符 / targets 数量问题必须在这里暴露）
    render_problems: list[str] = []
    for case in dataset.cases:
        try:
            render_question(case)
        except Exception as exc:
            render_problems.append(f"{case.question_id}: {exc}")

    checks.append(
        {
            "name": "question_rendering",
            "status": "failed" if render_problems else "passed",
            "detail": "; ".join(render_problems[:5])
            or f"all {len(dataset.cases)} questions render cleanly",
        }
    )

    # 2. 输出目录可写（以写入成败为准；探测文件的清理失败不算目录不可写）
    output_dir = Path(config.output_dir)
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        probe = output_dir / ".dry_run_probe"
        probe.write_text("ok", encoding="utf-8")
        output_status = "passed"
        output_detail = str(output_dir)
        try:
            probe.unlink()
        except OSError:
            # 只影响清理（沙箱/UNC 可能拦删除），不影响可写性结论。
            warnings.append(f"探测文件清理失败，残留：{probe}")
    except OSError as exc:
        output_status = "failed"
        output_detail = f"{output_dir}: {exc}"

    checks.append(
        {"name": "output_dir_writable", "status": output_status, "detail": output_detail}
    )

    # 3. 付费闸门状态
    if not config.allow_paid_calls:
        gate_status = "skipped"
        gate_detail = "付费调用未启用（默认：本次为纯预检，不会产生费用）"
    elif not config.provider or not config.model:
        missing = [name for name in ("provider", "model") if not getattr(config, name)]
        gate_status = "failed"
        gate_detail = f"真实评估需要显式提供：{missing}"
    else:
        gate_status = "passed"
        gate_detail = f"provider={config.provider}, model={config.model}"

    checks.append({"name": "paid_call_gate", "status": gate_status, "detail": gate_detail})

    # 4. 配置合理性
    config_problems: list[str] = []
    if config.budget.max_questions < 1:
        config_problems.append("max_questions must be >= 1")

    checks.append(
        {
            "name": "config_sanity",
            "status": "failed" if config_problems else "passed",
            "detail": "; ".join(config_problems) or "ok",
        }
    )

    if config.allow_paid_calls and config.budget.max_total_tokens is None:
        warnings.append(
            "真实评估未设置 token 预算上限（max_total_tokens=null），费用保护只剩题数与调用数维度"
        )

    planned = min(len(dataset.cases), config.budget.max_questions)
    if planned < len(dataset.cases):
        warnings.append(
            f"预算只允许执行 {planned}/{len(dataset.cases)} 题，其余将被跳过"
        )

    behaviors: dict[str, int] = {}
    endpoints: dict[str, int] = {}
    for case in dataset.cases:
        behaviors[case.expected_behavior.value] = behaviors.get(
            case.expected_behavior.value, 0
        ) + 1
        endpoints[case.endpoint] = endpoints.get(case.endpoint, 0) + 1

    return {
        "mode": "dry_run",
        "is_preflight": True,
        "preflight_note": (
            "dry-run 预检：未调用任何 Provider，不产生真实模型质量指标；"
            "本结果只用于确认题集、参数与输出路径。"
        ),
        "dataset_version": dataset.version,
        "dataset_sha256": dataset_sha256(dataset),
        "n_cases": len(dataset.cases),
        "category_counts": category_counts(dataset),
        "endpoint_counts": dict(sorted(endpoints.items())),
        "behavior_counts": dict(sorted(behaviors.items())),
        "planned_questions": planned,
        "budget": {
            "limits": config.budget.limits(),
            "estimate_note": BudgetGuard(config.budget).summary()["estimate_note"],
        },
        "checks": checks,
        "checks_passed": all(check["status"] != "failed" for check in checks),
        "warnings": warnings,
        "preview_cases": [
            {
                "question_id": case.question_id,
                "category": case.category.value,
                "endpoint": case.endpoint,
                "expected_behavior": case.expected_behavior.value,
            }
            for case in sorted(dataset.cases, key=lambda item: item.question_id)[:5]
        ],
    }


# ---------------------------------------------------------------------------
# 真实评估（付费闸门 + 预算 + 逐题落盘）
# ---------------------------------------------------------------------------


def _gate_real_evaluation(config: RunConfig) -> None:
    problems: list[str] = []

    if not config.allow_paid_calls:
        problems.append(
            "真实评估需要显式授权（--enable-paid-call）；未授权时拒绝调用真实 Provider"
        )

    if not config.provider:
        problems.append("provider 未设置（--provider）")

    if not config.model:
        problems.append("model 未设置（--model）")

    if problems:
        raise EvaluationError(problems)


def _error_record(case: QuestionCase, exc: Exception) -> dict:
    """runner 抛异常时的兜底记录：工程失败，保留题目字段，不带异常消息。

    异常 message 可能携带请求体或凭据，只记类型。"""

    return {
        "question_id": case.question_id,
        "category": case.category.value,
        "expected_behavior": case.expected_behavior.value,
        "status": "llm_error",
        "error_type": f"harness_exception:{type(exc).__name__}",
        "answer": None,
        "expected_chunk_ids": [],
        "evidence": [],
        "citation_audit": None,
        "verification": None,
        "tool_calls": [],
        "llm_calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "latency_ms": 0.0,
        "auto_abstained": False,
        "reference_answer_points": list(case.reference_answer_points),
        "http_status": None,
        "cited_document_ids": [],
    }


def run_real_evaluation(
    dataset: AgentQualityDataset,
    config: RunConfig,
    runner: Runner,
    snapshot_path: str | Path,
    *,
    run_id: str | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
    git_commit: str | None = None,
) -> dict:
    """执行真实评估。单题失败不连坐，逐题原子落盘。

    ``runner(case, rendered_question) -> record dict``：由 CLI 提供
    （HTTP + 响应投影）；单测注入 fake runner。返回的 record 结构即
    ``project_query_payload`` 的输出。
    """

    _gate_real_evaluation(config)

    evaluation_run_id = run_id or f"aq-{time.strftime('%Y%m%d-%H%M%S')}"
    started = started_at or _now_iso()

    guard = BudgetGuard(config.budget)
    cases = sorted(dataset.cases, key=lambda item: item.question_id)

    records: list[dict] = []
    skipped = 0
    skip_reason: str | None = None

    snapshot = {
        "snapshot_version": SNAPSHOT_VERSION,
        "kind": "execution_snapshot",
        "evaluation_run_id": evaluation_run_id,
        "mode": "real",
        "dataset_version": dataset.version,
        "dataset_sha256": dataset_sha256(dataset),
        "git_commit": git_commit if git_commit is not None else current_git_commit(),
        "provider": config.provider,
        "model": config.model,
        "config": {
            "allow_paid_calls": config.allow_paid_calls,
            "delay_seconds": config.delay_seconds,
            **config.budget.limits(),
        },
        "started_at": started,
        "finished_at": None,
        "n_planned": min(len(cases), config.budget.max_questions),
        "n_executed": 0,
        "n_skipped": 0,
        "skip_reason": None,
        "cases": records,
        "budget_usage": guard.usage(),
        "cost": None,
    }

    path = Path(snapshot_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    for case in cases:
        reason = guard.allow_next(len(records))

        if reason is not None:
            skip_reason = reason
            skipped += 1
            continue

        question = render_question(case)

        try:
            record = runner(case, question)
        except Exception as exc:  # noqa: BLE001 —— 单题失败不连坐
            record = _error_record(case, exc)

        records.append(record)
        guard.record(record)

        # 逐题落盘：崩在这一刻，之前的结果都在。
        snapshot["n_executed"] = len(records)
        snapshot["n_skipped"] = skipped
        snapshot["skip_reason"] = skip_reason
        snapshot["budget_usage"] = guard.usage()
        save_snapshot(snapshot, path)

        if config.delay_seconds:
            time.sleep(config.delay_seconds)

    snapshot["finished_at"] = finished_at or _now_iso()
    snapshot["n_executed"] = len(records)
    snapshot["n_skipped"] = skipped
    snapshot["skip_reason"] = skip_reason
    snapshot["budget_usage"] = guard.usage()
    snapshot["cost"] = {
        "known_usage": guard.usage(),
        "estimated_cost_cny": guard.estimated_cost_cny,
        "estimate_only": True,
        "note": (
            "estimated_cost_cny 按运行时单价估算（若配置），非 Provider 实际账单；"
            "known_usage 为逐题记录的已发生用量。"
        ),
    }
    save_snapshot(snapshot, path)
    return snapshot


# ---------------------------------------------------------------------------
# 快照 IO 与校验
# ---------------------------------------------------------------------------


def save_snapshot(snapshot: dict, path: str | Path) -> Path:
    """原子写：先写临时文件再 replace，避免半截 JSON。"""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")

    tmp.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp, target)
    return target


def load_snapshot(path: str | Path) -> dict:
    source = Path(path)

    if not source.exists():
        raise EvaluationError([f"snapshot not found: {source}"])

    try:
        snapshot = json.loads(source.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise EvaluationError([f"snapshot is not valid JSON: {exc}"]) from exc

    if not isinstance(snapshot, dict):
        raise EvaluationError(["snapshot root must be a JSON object"])

    return snapshot


_REQUIRED_SNAPSHOT_KEYS = (
    "snapshot_version",
    "kind",
    "evaluation_run_id",
    "dataset_version",
    "dataset_sha256",
    "cases",
)


def validate_snapshot(snapshot: dict, dataset: AgentQualityDataset | None = None) -> list[str]:
    """校验快照结构。返回问题清单，空列表表示通过。

    缺键不早退：结构问题与内容问题一次全部列出。
    """

    problems: list[str] = []
    missing = [key for key in _REQUIRED_SNAPSHOT_KEYS if key not in snapshot]
    problems.extend(f"missing key: {key}" for key in missing)

    if "snapshot_version" in snapshot and snapshot["snapshot_version"] != SNAPSHOT_VERSION:
        problems.append(
            f"snapshot_version mismatch: expected {SNAPSHOT_VERSION}, "
            f"got {snapshot['snapshot_version']}"
        )

    if "kind" in snapshot and snapshot["kind"] != "execution_snapshot":
        problems.append(
            f"kind mismatch: expected execution_snapshot, got {snapshot['kind']!r}"
        )

    cases = snapshot.get("cases")

    if not isinstance(cases, list):
        problems.append("cases must be a list")
        return problems

    for index, case in enumerate(cases):
        if not isinstance(case, dict) or "question_id" not in case:
            problems.append(f"cases[{index}] is not a valid record (missing question_id)")

    if dataset is not None:
        if snapshot["dataset_sha256"] != dataset_sha256(dataset):
            problems.append(
                "dataset_sha256 mismatch: snapshot "
                f"{snapshot['dataset_sha256']} != current dataset "
                f"{dataset_sha256(dataset)}"
            )

        known_ids = {case.question_id for case in dataset.cases}
        unknown = sorted({case["question_id"] for case in cases} - known_ids)

        if unknown:
            problems.append(f"snapshot case_id(s) not in dataset: {unknown}")

    return problems


# ---------------------------------------------------------------------------
# recompute（不调 Provider、不改快照）
# ---------------------------------------------------------------------------


def recompute_from_snapshot(
    snapshot_path: str | Path,
    dataset: AgentQualityDataset,
    human_review_path: str | Path | None = None,
    *,
    generated_at: str | None = None,
) -> dict:
    """从执行快照重算派生报告。

    - 不调用 Provider（本函数没有任何网络 / runner 入口）；
    - 不修改快照文件（只读）；
    - 数据集指纹、人审表绑定（run id + dataset sha）不匹配 → 明确报错。
    """

    snapshot = load_snapshot(snapshot_path)

    problems = validate_snapshot(snapshot, dataset=dataset)

    if problems:
        raise EvaluationError(problems)

    review_records: list[HumanReviewRecord] | None = None

    if human_review_path is not None:
        try:
            review_records = load_review_csv(
                human_review_path,
                expected_case_ids={case.question_id for case in dataset.cases},
                evaluation_run_id=snapshot["evaluation_run_id"],
                dataset_sha256=snapshot["dataset_sha256"],
            )
        except HumanReviewError as exc:
            raise EvaluationError(
                [f"human review binding failed:\n{exc}"]
            ) from exc

    report = build_derived_report(
        snapshot,
        dataset,
        review_records,
        generated_at=generated_at,
    )
    report["source_snapshot_path"] = str(snapshot_path)

    return report


# ---------------------------------------------------------------------------
# 响应投影（CLI 用：HTTP payload → 快照 record；纯函数）
# ---------------------------------------------------------------------------


def project_query_payload(
    case: QuestionCase,
    payload: dict,
    *,
    http_status: int,
    latency_ms: float,
    expected_chunk_ids: tuple[int, ...],
) -> dict:
    """把 ``/agent/query`` 响应投影成快照 record。

    引用文档（``cited_document_ids``）按最终 ``evidence[]`` 近似：该端点
    不暴露逐 claim 的文档 ID，这是已记录的口径限制（M3 的
    ``citation_source_conflict`` 因此只对"检索阶段就偏离 targets"敏感）。
    """

    from app.agent.abstention import find_abstention_marker

    answer = payload.get("answer")
    audit = payload.get("citation_audit")

    citation_audit = (
        {
            "total_claims": audit.get("total_claims", 0),
            "supported": audit.get("supported", 0),
            "unsupported": len(audit.get("unsupported") or []),
            "page_mismatched": len(audit.get("page_mismatched") or []),
            "has_any_citation": bool(audit.get("has_any_citation")),
        }
        if audit
        else None
    )

    evidence = [
        {
            "document_id": item.get("document_id", 0),
            "chunk_id": item.get("chunk_id", 0),
            "page_start": item.get("page_start", 1),
            "page_end": item.get("page_end", 1),
        }
        for item in payload.get("evidence") or []
    ]

    tool_calls = [
        {
            "name": call.get("name", ""),
            "status": call.get("status", ""),
            "elapsed_ms": call.get("elapsed_ms"),
            "error_type": call.get("error_type"),
        }
        for call in payload.get("tools") or []
    ]

    return {
        "question_id": case.question_id,
        "category": case.category.value,
        "expected_behavior": case.expected_behavior.value,
        "status": payload.get("status"),
        "error_type": payload.get("error_type"),
        "answer": answer,
        "expected_chunk_ids": list(expected_chunk_ids),
        "evidence": evidence,
        "citation_audit": citation_audit,
        "verification": None,
        "tool_calls": tool_calls,
        "llm_calls": payload.get("llm_calls", 0) or 0,
        "input_tokens": payload.get("input_tokens", 0) or 0,
        "output_tokens": payload.get("output_tokens", 0) or 0,
        "total_tokens": payload.get("total_tokens", 0) or 0,
        "latency_ms": latency_ms,
        "auto_abstained": find_abstention_marker(answer) is not None,
        "reference_answer_points": list(case.reference_answer_points),
        "http_status": http_status,
        "cited_document_ids": sorted({item["document_id"] for item in evidence}),
    }


def project_research_payload(
    case: QuestionCase,
    payload: dict,
    *,
    http_status: int,
    latency_ms: float,
    expected_chunk_ids: tuple[int, ...],
) -> dict:
    """把 ``/agent/research`` 响应投影成快照 record（最小映射）。

    已知限制（记录在报告 limitations）：research 端点不暴露逐题
    ``llm_calls`` 与逐 claim 引用计数，``tool_calls`` 只有总数；证据矩阵
    的逐字核验分布按 ``count_verified_quotes`` 同源逻辑暂不投影，
    检索 / 引用层对 research 题记 not_evaluated 而不是伪造数字。
    当前 v2 题集 90 题全部为 query 端点，此投影是前瞻兼容。
    """

    answer = payload.get("answer")
    usage = payload.get("usage") or {}

    return {
        "question_id": case.question_id,
        "category": case.category.value,
        "expected_behavior": case.expected_behavior.value,
        "status": payload.get("status"),
        "error_type": payload.get("degraded_reason"),
        "answer": answer,
        "expected_chunk_ids": list(expected_chunk_ids),
        "evidence": [],
        "citation_audit": None,
        "verification": None,
        "tool_calls": [],
        "llm_calls": 0,
        "input_tokens": usage.get("input_tokens", 0) or 0,
        "output_tokens": usage.get("output_tokens", 0) or 0,
        "total_tokens": usage.get("total_tokens", 0) or 0,
        "latency_ms": latency_ms or usage.get("latency_ms", 0.0),
        "auto_abstained": False,
        "reference_answer_points": list(case.reference_answer_points),
        "http_status": http_status,
        "cited_document_ids": [],
    }
