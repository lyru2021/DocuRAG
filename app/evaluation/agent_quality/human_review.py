"""P0-4 M4：人工语义审核——CSV 模板导出、填写导入、合并防覆盖与进度统计。

人审是这套评估里**唯一**可信的语义判据来源，所以本模块的四条底线：

1. **状态不冒充**：``unreviewed``（任务书称 not_evaluated）/ ``reviewed`` /
   ``disputed``（needs_revision）三态分明，复用 M1 的 ``ReviewStatus`` 枚举
   （CSV 侧收同义别名，不在本层另立状态）。语义判断用四值
   ``SemanticJudgment``：supported / unsupported / uncertain / not_applicable；
   **空值 = 没填**，与"无法判断"（uncertain）、"不适用"、"通过"全部区分开。
2. **模板不预填**：``export_review_template`` 只写 unreviewed 的空行——
   模型自评结果（M2 的自动列）绝不允许出现在模板里冒充人工判断。
3. **绑定可校验**：每行携带 ``evaluation_run_id`` + ``dataset_sha256``。
   导入时与期望值硬比对——旧审核表绑不上新一次 Agent 输出 / 新版题集。
4. **合并不覆盖**：``merge_reviews`` 只允许补空白，改既有结论必须显式
   修订（返回 problems，不静默生效）；备注追加保留，不丢弃。

进度与质量分表（遵守 M2 口径）：

- ``review_progress``：分母 = 待审核集合（全部样本），回答"还剩多少没审"。
- ``semantic_quality``：分母 = 已审且可判定（supported+unsupported）的样本，
  uncertain / not_applicable / 未审全部排除；0/0 → rate=None（n/a），
  n < 10 → reportable=False，只报计数。

CSV 用 UTF-8-SIG（Excel 双击直开），逗号 / 引号 / 换行 / 中文由 csv 模块转义。
纯 IO + 纯函数，不连库、不调模型。
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, replace
from datetime import date as date_type
from enum import Enum
from pathlib import Path
from typing import Sequence

from app.evaluation.agent_quality.schema import (
    AgentQualityDataset,
    ReviewStatus,
)
from app.evaluation.agent_quality.metrics import MIN_REPORTABLE_N

# 可人工填写的列。顺序即模板表头顺序（只读列在前）。
CSV_COLUMNS: tuple[str, ...] = (
    "case_id",
    "evaluation_run_id",
    "dataset_sha256",
    "review_status",
    "claim_support",
    "answer_completeness",
    "refusal_correctness",
    "reviewer_notes",
    "reviewer_id",
    "reviewed_at",
)

# 只读参考列：帮助审阅者定位题目，导入时校验后忽略，不参与任何判定。
READONLY_COLUMNS: tuple[str, ...] = (
    "category",
    "expected_behavior",
    "question",
)

# CSV 里允许出现的审核状态（含任务书用的同义别名）。
_REVIEW_STATUS_VALUES = {status.value for status in ReviewStatus}
_REVIEW_STATUS_ALIASES = {
    "not_evaluated": ReviewStatus.UNREVIEWED,
    "needs_revision": ReviewStatus.DISPUTED,
}

_JUDGMENT_FIELDS = ("claim_support", "answer_completeness", "refusal_correctness")


class HumanReviewError(ValueError):
    """人审数据不合法（缺列、非法枚举、重复、绑定不匹配等）。

    ``problems`` 收集**全部**问题后一次性抛出，调用方能一次看全，
    而不是逐行修逐行重跑（与 ``dataset.validate_against_lock`` 同一取向）。
    """

    def __init__(self, problems: Sequence[str]):
        self.problems = list(problems)
        super().__init__("human review validation failed:\n" + "\n".join(self.problems))


class SemanticJudgment(str, Enum):
    """语义判断四值。空（None）= 没填，不在枚举里。"""

    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    UNCERTAIN = "uncertain"
    NOT_APPLICABLE = "not_applicable"


@dataclass(frozen=True)
class HumanReviewRecord:
    """一行人审记录（全保真，不丢备注、不丢原始判断值）。

    ``source_row`` 是该行在 CSV 里的行号（表头为 1），用于把诊断结果
    追溯回原始审核记录。
    """

    case_id: str
    evaluation_run_id: str
    dataset_sha256: str
    review_status: ReviewStatus = ReviewStatus.UNREVIEWED
    claim_support: SemanticJudgment | None = None
    answer_completeness: SemanticJudgment | None = None
    refusal_correctness: SemanticJudgment | None = None
    reviewer_notes: str = ""
    reviewer_id: str | None = None
    reviewed_at: date_type | None = None
    source_row: int | None = None


# ---------------------------------------------------------------------------
# 模板导出
# ---------------------------------------------------------------------------


def export_review_template(
    dataset: AgentQualityDataset,
    evaluation_run_id: str,
    dataset_sha256: str,
    path: str | Path,
) -> Path:
    """导出供人工填写的审核模板。

    每题一行、按 ``question_id`` 排序；状态一律 unreviewed，三个判断列、
    备注列全部留空——**绝不**把任何自动结果写成已审核状态。
    只读参考列（类别 / 预期行为 / 题面）仅为方便审阅，导入时被忽略。
    """

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    header = (*READONLY_COLUMNS, *CSV_COLUMNS)

    with open(target, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)

        for case in sorted(dataset.cases, key=lambda item: item.question_id):
            writer.writerow(
                [
                    case.category.value,
                    case.expected_behavior.value,
                    case.question,
                    case.question_id,
                    evaluation_run_id,
                    dataset_sha256,
                    ReviewStatus.UNREVIEWED.value,
                    "",  # claim_support
                    "",  # answer_completeness
                    "",  # refusal_correctness
                    "",  # reviewer_notes
                    "",  # reviewer_id
                    "",  # reviewed_at
                ]
            )

    return target


# ---------------------------------------------------------------------------
# 导入与校验
# ---------------------------------------------------------------------------


def _parse_review_status(value: str, problems: list[str], row: int) -> ReviewStatus | None:
    if value in _REVIEW_STATUS_VALUES:
        return ReviewStatus(value)

    if value in _REVIEW_STATUS_ALIASES:
        return _REVIEW_STATUS_ALIASES[value]

    problems.append(
        f"row {row}: invalid review_status {value!r}; "
        f"expected one of {sorted(_REVIEW_STATUS_VALUES | set(_REVIEW_STATUS_ALIASES))}"
    )
    return None


def _parse_judgment(
    field: str, value: str, problems: list[str], row: int
) -> SemanticJudgment | None:
    if value == "":
        return None

    try:
        return SemanticJudgment(value)
    except ValueError:
        valid = [item.value for item in SemanticJudgment]
        problems.append(
            f"row {row}: invalid {field} {value!r}; expected one of {valid} (or blank)"
        )
        return None


def load_review_csv(
    path: str | Path,
    *,
    expected_case_ids: set[str],
    evaluation_run_id: str | None,
    dataset_sha256: str | None,
) -> list[HumanReviewRecord]:
    """读取人工填写后的 CSV 并做全量校验。

    校验项：表头（必需列齐全、无未知列）、枚举值、``case_id`` 已知且唯一、
    ``evaluation_run_id`` / ``dataset_sha256`` 与期望一致（防旧表绑新结果）、
    状态与判断列自洽（reviewed 必须有判断；unreviewed 不得有判断）、
    ``reviewed_at`` 是合法 ISO 日期。

    传入 ``evaluation_run_id=None`` / ``dataset_sha256=None`` 可跳过对应绑定
    校验（仅建议用于模板自检）。
    """

    source = Path(path)

    if not source.exists():
        raise HumanReviewError([f"file not found: {source}"])

    with open(source, encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        header = reader.fieldnames or []
        rows = list(reader)

    problems: list[str] = []

    header_set = set(header)
    required = set(CSV_COLUMNS)
    allowed = required | set(READONLY_COLUMNS)

    for column in sorted(required - header_set):
        problems.append(f"missing required column: {column}")

    for column in sorted(header_set - allowed):
        problems.append(f"unknown column: {column}")

    if problems:
        # 列结构错时行级校验无意义，直接失败。
        raise HumanReviewError(problems)

    records: list[HumanReviewRecord] = []
    seen: set[str] = set()

    for row_number, row in enumerate(rows, start=2):
        case_id = (row.get("case_id") or "").strip()
        row_problems: list[str] = []

        if not case_id:
            row_problems.append(f"row {row_number}: empty case_id")
        elif case_id in seen:
            row_problems.append(f"row {row_number}: duplicate case_id {case_id}")
        elif case_id not in expected_case_ids:
            row_problems.append(
                f"row {row_number}: unknown case_id {case_id}; "
                f"not in current dataset"
            )

        run_value = (row.get("evaluation_run_id") or "").strip()
        sha_value = (row.get("dataset_sha256") or "").strip()

        if not run_value:
            row_problems.append(f"row {row_number}: empty evaluation_run_id")
        elif evaluation_run_id is not None and run_value != evaluation_run_id:
            row_problems.append(
                f"row {row_number}: evaluation_run_id mismatch: "
                f"expected {evaluation_run_id}, got {run_value}"
            )

        if not sha_value:
            row_problems.append(f"row {row_number}: empty dataset_sha256")
        elif dataset_sha256 is not None and sha_value != dataset_sha256:
            row_problems.append(
                f"row {row_number}: dataset_sha256 mismatch: "
                f"expected {dataset_sha256}, got {sha_value}"
            )

        status_value = (row.get("review_status") or "").strip()
        status = _parse_review_status(status_value, row_problems, row_number)

        judgments: dict[str, SemanticJudgment | None] = {}

        for field in _JUDGMENT_FIELDS:
            judgments[field] = _parse_judgment(
                field, (row.get(field) or "").strip(), row_problems, row_number
            )

        if status is ReviewStatus.REVIEWED and all(
            judgments[field] is None for field in _JUDGMENT_FIELDS
        ):
            row_problems.append(
                f"row {row_number}: review_status=reviewed but no judgment filled "
                f"(claim_support / answer_completeness / refusal_correctness)"
            )

        if status is ReviewStatus.UNREVIEWED and any(
            judgments[field] is not None for field in _JUDGMENT_FIELDS
        ):
            row_problems.append(
                f"row {row_number}: judgments present but review_status=unreviewed; "
                f"fill the judgments only after changing the status"
            )

        reviewed_at_value = (row.get("reviewed_at") or "").strip()
        reviewed_at: date_type | None = None

        if reviewed_at_value:
            try:
                reviewed_at = date_type.fromisoformat(reviewed_at_value)
            except ValueError:
                row_problems.append(
                    f"row {row_number}: invalid reviewed_at "
                    f"{reviewed_at_value!r}; expected ISO date YYYY-MM-DD"
                )

        notes = (row.get("reviewer_notes") or "").strip("\n")
        reviewer_id = (row.get("reviewer_id") or "").strip() or None

        problems.extend(row_problems)

        if not row_problems:
            seen.add(case_id)
            records.append(
                HumanReviewRecord(
                    case_id=case_id,
                    evaluation_run_id=run_value,
                    dataset_sha256=sha_value,
                    review_status=status or ReviewStatus.UNREVIEWED,
                    claim_support=judgments["claim_support"],
                    answer_completeness=judgments["answer_completeness"],
                    refusal_correctness=judgments["refusal_correctness"],
                    reviewer_notes=notes,
                    reviewer_id=reviewer_id,
                    reviewed_at=reviewed_at,
                    source_row=row_number,
                )
            )

    if problems:
        raise HumanReviewError(problems)

    return records


# ---------------------------------------------------------------------------
# 转换到 M3 诊断
# ---------------------------------------------------------------------------

# 四值判断 → M3 ``HumanReview`` 的 bool | None：
# supported → True；unsupported → False；
# uncertain / not_applicable → None（在 M3 里保持 not_evaluated 语义，
# 不冒充通过也不冒充失败）。空（没填）同样是 None。
_JUDGMENT_TO_BOOL = {
    SemanticJudgment.SUPPORTED: True,
    SemanticJudgment.UNSUPPORTED: False,
    SemanticJudgment.UNCERTAIN: None,
    SemanticJudgment.NOT_APPLICABLE: None,
}


def to_diagnostic_review(record: HumanReviewRecord):
    """把全保真记录投影成 M3 ``diagnostics.HumanReview``。

    ``refusal_correctness`` 对应 M3 的 ``behavior_correct``（命名沿用任务书，
    含义一致：按 ``expected_behavior`` 判定行为对错）。M3 的三个布尔字段
    与 CSV 的三个判断列一一对应。
    """

    # 局部导入避免模块级循环依赖（diagnostics 不 import 本模块，
    # 但保持导入延迟可让两条路径都安全）。
    from app.evaluation.agent_quality.diagnostics import HumanReview

    if record.source_row is not None:
        source_reference = f"human_review.csv#row={record.source_row}"
    else:
        source_reference = f"human_review.csv#case_id={record.case_id}"

    return HumanReview(
        case_id=record.case_id,
        status=record.review_status,
        claim_support=_JUDGMENT_TO_BOOL.get(record.claim_support),
        answer_completeness=_JUDGMENT_TO_BOOL.get(record.answer_completeness),
        behavior_correct=_JUDGMENT_TO_BOOL.get(record.refusal_correctness),
        source_reference=source_reference,
        reviewer=record.reviewer_id,
    )


# ---------------------------------------------------------------------------
# 合并（防覆盖）
# ---------------------------------------------------------------------------


def merge_reviews(
    existing: Sequence[HumanReviewRecord],
    incoming: Sequence[HumanReviewRecord],
) -> tuple[list[HumanReviewRecord], list[str]]:
    """把新填写的审核表合并进既有记录。

    规则（刻意保守，宁可拒绝也不静默改结论）：

    - 判断列（三个语义字段）：只允许填空白；改既有值 → 记入 problems、
      保留旧值。修订结论必须显式重来（或走 needs_revision 流程）。
    - 状态：``unreviewed`` 的输入永不降级既有状态；``disputed`` 输入
      视为显式修订动作，允许覆盖。
    - 绑定列（run id / dataset sha）：不一致 → problems，保留旧值。
    - 备注：**追加**（``旧 | 新``），永不丢弃任何一轮的人工备注。
    - ``reviewer_id`` / ``reviewed_at``：视为最近编辑的元数据，新值优先。
    - 新 ``case_id`` 直接加入。

    输出按 ``case_id`` 排序，与输入顺序无关。
    """

    by_id = {record.case_id: record for record in existing}
    problems: list[str] = []

    for record in incoming:
        current = by_id.get(record.case_id)

        if current is None:
            by_id[record.case_id] = record
            continue

        if record.evaluation_run_id != current.evaluation_run_id:
            problems.append(
                f"case_id={record.case_id}: evaluation_run_id mismatch "
                f"({current.evaluation_run_id} vs {record.evaluation_run_id}); "
                f"kept existing"
            )

        if record.dataset_sha256 != current.dataset_sha256:
            problems.append(
                f"case_id={record.case_id}: dataset_sha256 mismatch; kept existing"
            )

        updates: dict = {}

        for field in _JUDGMENT_FIELDS:
            old_value = getattr(current, field)
            new_value = getattr(record, field)

            if new_value is None:
                continue

            if old_value is None:
                updates[field] = new_value
            elif new_value is not old_value:
                problems.append(
                    f"case_id={record.case_id}: refusing to overwrite "
                    f"{field} {old_value.value} -> {new_value.value}; kept existing"
                )

        if current.review_status is ReviewStatus.REVIEWED:
            merged_status = current.review_status
        elif record.review_status is ReviewStatus.UNREVIEWED:
            merged_status = current.review_status
        else:
            merged_status = record.review_status

        if current.reviewer_notes and record.reviewer_notes:
            if record.reviewer_notes not in current.reviewer_notes:
                merged_notes = (
                    f"{current.reviewer_notes} | {record.reviewer_notes}"
                )
            else:
                merged_notes = current.reviewer_notes
        else:
            merged_notes = record.reviewer_notes or current.reviewer_notes

        updates["review_status"] = merged_status
        updates["reviewer_notes"] = merged_notes
        updates["reviewer_id"] = record.reviewer_id or current.reviewer_id
        updates["reviewed_at"] = record.reviewed_at or current.reviewed_at

        by_id[record.case_id] = replace(current, **updates)

    merged = [by_id[case_id] for case_id in sorted(by_id)]
    return merged, problems


# ---------------------------------------------------------------------------
# 统计（进度与质量分表）
# ---------------------------------------------------------------------------


def _rate(numerator: int, denominator: int) -> dict:
    """与 ``metrics._rate`` 同一口径：0/0 → None；n < 10 → reportable=False。"""

    return {
        "numerator": numerator,
        "denominator": denominator,
        "rate": (numerator / denominator) if denominator else None,
        "reportable": denominator >= MIN_REPORTABLE_N,
    }


def review_progress(records: Sequence[HumanReviewRecord]) -> dict:
    """审核进度统计。分母 = 待审核集合（全部记录），与质量指标分开。

    只回答"审了多少、还剩多少、各状态/各结论多少条"，
    不产出任何 Agent 质量结论。
    """

    ordered = sorted(records, key=lambda record: record.case_id)

    status_counts = {
        "reviewed": 0,
        "unreviewed": 0,
        "disputed": 0,
    }
    judgment_counts = {
        field: {
            "supported": 0,
            "unsupported": 0,
            "uncertain": 0,
            "not_applicable": 0,
        }
        for field in _JUDGMENT_FIELDS
    }

    for record in ordered:
        status_counts[record.review_status.value] += 1

        for field in _JUDGMENT_FIELDS:
            value = getattr(record, field)

            if value is not None:
                judgment_counts[field][value.value] += 1

    reviewed = status_counts["reviewed"]

    return {
        "total": len(ordered),
        "status_counts": status_counts,
        # 任务书口径的别名（not_evaluated / needs_revision）便于报告直接引用。
        "not_evaluated": status_counts["unreviewed"],
        "needs_revision": status_counts["disputed"],
        "judgment_counts": judgment_counts,
        "reviewed_rate": _rate(reviewed, len(ordered)),
        "deterministic": True,
        "denominator_definition": "all cases of this evaluation run",
    }


def semantic_quality(records: Sequence[HumanReviewRecord]) -> dict:
    """人工语义质量指标。分母 = 已审且可判定（supported+unsupported）样本。

    与 ``review_progress`` 严格分表：uncertain、not_applicable、未审核、
    待修订都不进质量指标分母——"判断不了"永远不算成"错了"或"对了"。
    """

    ordered = sorted(records, key=lambda record: record.case_id)

    result: dict = {
        "n_records": len(ordered),
        "denominator_definition": (
            "reviewed cases with decidable judgment "
            "(supported + unsupported) per field"
        ),
    }

    for field in _JUDGMENT_FIELDS:
        reviewed = [
            record
            for record in ordered
            if record.review_status is ReviewStatus.REVIEWED
        ]
        supported = sum(
            1
            for record in reviewed
            if getattr(record, field) is SemanticJudgment.SUPPORTED
        )
        unsupported = sum(
            1
            for record in reviewed
            if getattr(record, field) is SemanticJudgment.UNSUPPORTED
        )

        result[field] = {
            "supported": supported,
            "unsupported": unsupported,
            "n_decidable": supported + unsupported,
            **_rate(supported, supported + unsupported),
        }

    result["limitations"] = [
        "uncertain / not_applicable / unreviewed / disputed 记录不进入分母；",
        "n < 10 时只报计数（reportable=False），不报百分比；",
        "0 个可判定样本时 rate=None，报告写 n/a，不写 0.0。",
    ]

    return result
