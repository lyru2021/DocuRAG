"""题集加载、版本指纹与题面渲染。

``dataset_sha256`` 是「同一份题集」的唯一凭据，横向比较时用它拦住
"拿 A 版题集的结果去和 B 版比"。它按**规范化后的内容**计算，不是按文件字节：
调整 JSON 缩进、换个字段顺序不会改变指纹，只有真正改到题目内容才会变。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from pathlib import Path

from app.evaluation.agent_quality.schema import (
    AgentQualityDataset,
    Category,
    QuestionCase,
)

# 题面占位符到 ``targets`` 下标的映射。用「第 N 篇」这种词会让模型
# 自己猜轮次，换成显式文档 ID 才和检索、引用对得上。
PLACEHOLDERS: dict[str, int] = {
    "{first}": 0,
    "{second}": 1,
    "{third}": 2,
}


class DatasetError(ValueError):
    """题集自身不合法（占位符多于目标文档、类别未知等）。"""


def load_dataset(path: str | Path) -> AgentQualityDataset:
    """读取并校验题集。校验失败直接抛 pydantic 的 ValidationError。"""

    raw = Path(path).read_text(encoding="utf-8")
    return AgentQualityDataset.model_validate(json.loads(raw))


def canonical_payload(dataset: AgentQualityDataset) -> str:
    """规范化序列化：排序键、无多余空白、保留中文原样。"""

    return json.dumps(
        dataset.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def dataset_sha256(dataset: AgentQualityDataset) -> str:
    return hashlib.sha256(canonical_payload(dataset).encode("utf-8")).hexdigest()


def category_counts(dataset: AgentQualityDataset) -> dict[str, int]:
    """按类别计数，键固定为枚举值并按字母序输出，保证报告结构稳定。"""

    counter = Counter(case.category.value for case in dataset.cases)
    return {
        category.value: counter.get(category.value, 0)
        for category in sorted(Category, key=lambda item: item.value)
    }


def render_question(case: QuestionCase) -> str:
    """把 ``{first}`` / ``{second}`` 换成实际文档 ID。

    占位符数量超过 ``targets`` 长度时抛错——这通常意味着题目从两篇改成三篇
    对比时忘了补目标文档，静默替换会渲染出 ``{third}`` 字面量发给模型。
    """

    text = case.question
    used = [name for name in PLACEHOLDERS if name in text]

    if not used:
        return text

    needed = max(PLACEHOLDERS[name] for name in used) + 1

    if needed > len(case.targets):
        raise DatasetError(
            f"{case.question_id}: question needs {needed} targets, "
            f"but declares {len(case.targets)}"
        )

    for name in used:
        text = text.replace(name, str(case.targets[PLACEHOLDERS[name]]))

    return text


def validate_against_lock(
    dataset: AgentQualityDataset,
    expected_counts: dict[str, int],
    expected_ids: set[str],
) -> list[str]:
    """数据集锁：返回所有不一致项，空列表表示通过。

    不直接抛异常，是为了让调用方（单测 / 主脚本）能一次把差异全列出来，
    而不是逐条改逐条重跑。**删题、改 ID、改类别都会在这里暴露**。
    """

    problems: list[str] = []

    actual_counts = category_counts(dataset)

    for category, expected in sorted(expected_counts.items()):
        actual = actual_counts.get(category, 0)

        if actual != expected:
            problems.append(
                f"category {category}: expected {expected}, got {actual}"
            )

    actual_ids = {case.question_id for case in dataset.cases}

    for missing in sorted(expected_ids - actual_ids):
        problems.append(f"missing question_id: {missing}")

    for extra in sorted(actual_ids - expected_ids):
        problems.append(f"unexpected question_id: {extra}")

    return problems


_ANCHOR_WHITESPACE = re.compile(r"\s+")


def normalize_anchor_text(text: str) -> str:
    """把连续空白压成一个空格，用于「锚点是否在正文里」的宽松比较。

    只用于**诊断**（解释为什么解析失败），实际解析必须用原文精确匹配：
    PDF 抽取会产生 ``\\n`` 和双空格，若解析时也做归一化，就等于允许
    锚点与正文不完全一致，锚点会逐渐退化成模糊搜索。
    """

    return _ANCHOR_WHITESPACE.sub(" ", text).strip()
