"""P1-1 / B-0：固定检索查询集（纯函数、可复现、不连数据库）。

三组查询，各自独立报告，**不得混用**：

* **A 锚点原文**：逐字使用题集里的标准证据锚点。它是「检索器能否找回
  已知原文」的**上界**，绝不能当成真实用户查询的召回率。
* **B 内容关键词**：从锚点里抽实义术语（去停用词与通用学术词），
  测量术语检索与排序能力。
* **C 题干字段词**：从题干 + ``expected_fields`` + 参考答案要点抽词，
  近似实际 Agent / 确定性规划器发出的查询形态。

固定性保证：

* 生成规则以常量形式写进产物的 ``generation_rules``；
* 全部规则是纯 stdlib 字符串运算，不含时间戳、随机数、数据库状态；
* ``query_set_sha256`` 对规范化 JSON 计算，重复生成必须一致；
* 每组查询绑定 ``dataset_sha256``、``evaluation_run_id``、
  ``snapshot_dataset_sha256``，以及题集内容哈希；
* 逐题校验「锚点数 == 快照 expected_chunk_ids 数」，错位直接报错，
  避免静默用错目标 chunk。

本模块**不写入任何文件**、**不读 PDF 正文**、**不调用模型**。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

QUERY_SET_VERSION = "b0-v1"
MAX_KEYWORDS = 8
TOP_K_VALUES: list[int] = [5, 10, 20]
CANDIDATE_LIMIT = max(TOP_K_VALUES)  # 20：一次取足，top-k 只做列表截断
QUERY_MAX_CHARS = 300  # 与 SearchChunksArgs.query 上限一致
RETRIEVAL_MODES: list[str] = ["literal", "fts", "hybrid"]
GROUPS: tuple[str, ...] = ("A", "B", "C")

# 纯功能词：三组都去掉。
FUNCTION_WORDS: frozenset[str] = frozenset(
    {
        "a", "all", "also", "an", "and", "any", "are", "as", "at", "be",
        "been", "both", "but", "by", "can", "each", "for", "from", "has",
        "have", "however", "into", "is", "it", "its", "may", "more", "not",
        "of", "on", "one", "only", "or", "our", "show", "shows", "such",
        "than", "that", "the", "their", "these", "this", "those", "three",
        "to", "two", "used", "use", "using", "via", "was", "we", "were",
        "when", "where", "which", "while", "with", "based", "first",
        "second", "third", "document", "doc", "paper", "papers", "study",
        "proposed", "described", "given", "following", "well", "within",
    }
)

# 通用学术词：仅 B 组去掉，让 B 更聚焦实义术语；C 组保留（贴近字段查询）。
ACADEMIC_GENERIC: frozenset[str] = frozenset(
    {
        "approach", "method", "methods", "model", "models", "results",
        "result", "network", "framework", "system", "performance",
        "evaluation", "experimental", "analysis", "novel", "new",
    }
)

_WORD = re.compile(r"[a-z][a-z0-9\-]{2,}")
_PLACEHOLDERS: dict[str, int] = {
    "{first}": 0,
    "{second}": 1,
    "{third}": 2,
}

GENERATION_RULES: dict[str, Any] = {
    "A_anchor_verbatim": (
        "query = expected_evidence[i].anchor.strip(); no normalization, "
        "no tokenization, no truncation (anchors are 13-125 chars). "
        "UPPER BOUND ONLY: measures whether the retriever can return a known "
        "verbatim span; never report as real user-query recall."
    ),
    "B_content_keywords": (
        "lowercase anchor; regex [a-z][a-z0-9-]{2,}; drop FUNCTION_WORDS "
        "and ACADEMIC_GENERIC; dedupe preserving order; take first "
        "MAX_KEYWORDS; join with single spaces; fallback if empty."
    ),
    "C_question_fields": (
        "render {first}/{second}/{third} to targets; concatenate question + "
        "expected_fields + reference_answer_points; lowercase; regex "
        "[a-z][a-z0-9-]{2,}; drop FUNCTION_WORDS only (keep field words such "
        "as dataset/metrics/accuracy); prepend expected_fields terms; dedupe "
        "preserving order; take first MAX_KEYWORDS; join with spaces."
    ),
    "keyword_tokenizer": r"regex [a-z][a-z0-9\-]{2,} on lowercased text; strip trailing '-'",
    "stopwords": sorted(FUNCTION_WORDS),
    "academic_generic_removed_in_B": sorted(ACADEMIC_GENERIC),
    "max_keywords": MAX_KEYWORDS,
    "query_max_chars": QUERY_MAX_CHARS,
    "candidate_limit": CANDIDATE_LIMIT,
    "top_k_values": list(TOP_K_VALUES),
    "modes": list(RETRIEVAL_MODES),
    "document_scope": (
        "anchor_document: every query is executed with document_id = the "
        "anchor's own document_id, identical across all groups/modes/top-k; "
        "target_document_ids (case.targets) is recorded for reference only. "
        "This isolates in-document chunk retrieval (the P1-1 stage-A failure "
        "layer) and is an UPPER BOUND relative to an Agent that may omit the "
        "document_id filter."
    ),
    "top_k_application": (
        "one SQL call per (query, mode) at candidate_limit=20; Recall@5/10/20 "
        "are truncations of that same ordered list. The query text, document "
        "scope and corpus never change between modes or top-k values."
    ),
    "rrf": (
        "hybrid = literal(candidate_limit) + fts(candidate_limit) fed into "
        "app.services.rrf_fusion.reciprocal_rank_fusion(k=60); pre-fusion "
        "candidates and post-fusion ranks are written to the trace."
    ),
    "group_isolation": (
        "A/B/C aggregate into separate report blocks; no cross-group pooling."
    ),
}


def _canonical(payload: Any) -> str:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _render_question(question: str, targets: list[int]) -> str:
    text = question
    for name, index in _PLACEHOLDERS.items():
        if name in text:
            value = str(targets[index]) if index < len(targets) else name
            text = text.replace(name, value)
    return text


def _keywords(
    text: str,
    *,
    stopwords: frozenset[str],
    max_n: int,
) -> list[str]:
    lowered = text.lower().replace("\u2011", "-")
    seen: set[str] = set()
    ordered: list[str] = []
    for match in _WORD.findall(lowered):
        word = match.strip("-")
        if len(word) < 3 or word in stopwords or word in seen:
            continue
        seen.add(word)
        ordered.append(word)
        if len(ordered) >= max_n:
            break
    return ordered


def _content_keywords(anchor: str) -> str:
    words = _keywords(
        anchor,
        stopwords=FUNCTION_WORDS | ACADEMIC_GENERIC,
        max_n=MAX_KEYWORDS,
    )
    if not words:
        # 保底：放宽到只去功能词，仍为空则给一个固定中性词。
        words = _keywords(anchor, stopwords=FUNCTION_WORDS, max_n=MAX_KEYWORDS)
    return " ".join(words) if words else "evidence"


def _question_field_words(case: dict[str, Any]) -> str:
    targets = [int(value) for value in case.get("targets", [])]
    question = _render_question(str(case.get("question", "")), targets)
    fields = [str(item) for item in case.get("expected_fields", [])]
    points = [str(item) for item in case.get("reference_answer_points", [])]
    source = " ".join([question, *fields, *points])

    words = _keywords(source, stopwords=FUNCTION_WORDS, max_n=MAX_KEYWORDS)
    # 字段名优先，贴近「题干字段查询」语义；去重保序。
    field_words = [
        word
        for word in _keywords(" ".join(fields), stopwords=FUNCTION_WORDS, max_n=MAX_KEYWORDS)
        if word not in words
    ]
    combined = (field_words + words)[:MAX_KEYWORDS]
    return " ".join(combined) if combined else "detection"


def recall_at_k(ranked: list[int], target: int, k: int) -> int:
    """目标 chunk 出现在前 k 条候选里记 1，否则 0。"""

    return int(target in ranked[:k])


def classify_failure(
    *,
    target: int,
    candidate_chunk_ids: list[int],
    ranked_chunk_ids: list[int],
    k: int,
    pool_full: bool,
) -> str:
    """区分命中 / 排序失败 / 候选失败 / 证据池截断。

    * ``hit``：目标进 top-k。
    * ``evidence_pool_truncated``：目标在候选池但被证据池上限挤掉
      （Agent 层 ``collect_evidence(max_evidence=10)``，B-0 离线基准只能
      从快照标注，不能从 SQL 直接观测）。
    * ``ranking``：目标在候选池但排序后落到 top-k 之外。
    * ``candidate``：目标根本没进 SQL 候选池。
    """

    if recall_at_k(ranked_chunk_ids, target, k):
        return "hit"
    if target not in candidate_chunk_ids:
        return "candidate"
    if pool_full:
        return "evidence_pool_truncated"
    return "ranking"


def empty_report(query_set: dict[str, Any]) -> dict[str, Any]:
    """报告骨架：无实测数据时状态为 awaiting_benchmark_data。

    用于明确「没有实际基准数据，不得声称某种检索优化有效」。
    """

    def group_block(group: str) -> dict[str, Any]:
        return {
            "group": group,
            "label": {
                "A": "anchor verbatim (upper bound, NOT user recall)",
                "B": "content keywords",
                "C": "question field words",
            }[group],
            "status": "awaiting_benchmark_data",
            "n_queries": sum(
                1 for q in query_set["queries"] if q["group"] == group
            ),
            "modes": {
                mode: {
                    "recall_at": {str(k): None for k in TOP_K_VALUES},
                    "candidate_hit_rate": None,
                    "all_anchor_hit_rate": None,
                    "latency_p50_ms": None,
                    "latency_p95_ms": None,
                    "irrelevant_result_ratio": None,
                    "target_rank_median": None,
                    "sql_queries": None,
                    "tool_calls": None,
                    "failure_layers": {
                        "hit": None,
                        "ranking": None,
                        "candidate": None,
                        "evidence_pool_truncated": None,
                    },
                }
                for mode in RETRIEVAL_MODES
            },
        }

    return {
        "report_kind": "b0_retrieval_offline",
        "version": query_set["version"],
        "evaluation_kind": "Retrieval Offline Evaluation",
        "agent_quality_claim": False,
        "group_isolation": True,
        "A_is_upper_bound_not_user_recall": True,
        "status": "awaiting_benchmark_data",
        "query_set_sha256": query_set["query_set_sha256"],
        "dataset_sha256": query_set["dataset_sha256"],
        "evaluation_run_id": query_set["evaluation_run_id"],
        "top_k_values": list(TOP_K_VALUES),
        "modes": list(RETRIEVAL_MODES),
        "groups": {group: group_block(group) for group in GROUPS},
        "comparison_to_agent_baseline": {
            "note": (
                "PostgreSQL Retrieval Recall (this benchmark) and Agent "
                "Collected Evidence Recall (M6-B 54.2%) have different "
                "denominators: the latter is capped by collect_evidence "
                "(max_evidence=10) and the tool budget. They must not be "
                "compared as the same metric."
            ),
            "m6b_evidence_recall_micro": 0.5423728813559322,
            "m6b_anchors_hit": 64,
            "m6b_anchors_expected": 118,
        },
        "limitations": [
            "A 组是锚点原文上界，不是真实用户查询召回率。",
            "document_id 固定为锚点所属文档，是「已知目标文档」上界；"
            "真实 Agent 可能不带该过滤。",
            "离线基准不调用 LLM，不能据此宣称完整 Agent 质量提高。",
            "证据池截断来自 Agent 层，离线 SQL 基准只能标注、不能直接观测。",
        ],
    }


def build_query_set(dataset: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    """从冻结题集 + 冻结快照生成 118×3 = 354 条固定查询。"""

    snap_cases = {
        str(case["question_id"]): case
        for case in snapshot.get("cases", [])
    }

    dataset_sha256 = str(snapshot.get("dataset_sha256", ""))
    if not dataset_sha256:
        raise ValueError("snapshot is missing dataset_sha256")

    dataset_content_sha256 = _sha256(_canonical(dataset))

    queries: list[dict[str, Any]] = []
    n_cases_with_anchors = 0

    for case in dataset.get("cases", []):
        case_id = str(case["question_id"])
        anchors = case.get("expected_evidence", []) or []
        if not anchors:
            continue

        n_cases_with_anchors += 1
        snap_case = snap_cases.get(case_id)
        if snap_case is None:
            raise ValueError(f"case {case_id} missing from snapshot")

        expected_chunk_ids = snap_case.get("expected_chunk_ids", []) or []
        if len(anchors) != len(expected_chunk_ids):
            raise ValueError(
                f"case {case_id}: {len(anchors)} anchors but "
                f"{len(expected_chunk_ids)} expected_chunk_ids"
            )

        targets = [int(value) for value in case.get("targets", [])]

        for index, evidence in enumerate(anchors):
            anchor = str(evidence["anchor"])
            document_id = int(evidence["document_id"])
            if document_id not in targets:
                raise ValueError(
                    f"case {case_id} anchor {index}: document_id "
                    f"{document_id} outside targets {targets}"
                )

            group_queries: dict[str, str] = {
                "A": anchor.strip(),
                "B": _content_keywords(anchor),
                "C": _question_field_words(case),
            }

            for group in GROUPS:
                query = group_queries[group]
                if not query.strip() or len(query) > QUERY_MAX_CHARS:
                    raise ValueError(
                        f"case {case_id} anchor {index} group {group}: "
                        f"invalid query length {len(query)}"
                    )
                queries.append(
                    {
                        "query_id": f"{case_id}:a{index}:{group}",
                        "case_id": case_id,
                        "anchor_index": index,
                        "group": group,
                        "query": query,
                        "query_reference": f"qr-{_sha256(query)[:12]}",
                        "document_id": document_id,
                        "target_document_ids": list(targets),
                        "target_chunk_id": int(expected_chunk_ids[index]),
                        "expected_page": evidence.get("page"),
                        "category": str(case.get("category", "")),
                        "expected_behavior": str(case.get("expected_behavior", "")),
                        "limit": CANDIDATE_LIMIT,
                    }
                )

    body: dict[str, Any] = {
        "version": QUERY_SET_VERSION,
        "report_kind": "b0_fixed_query_set",
        "evaluation_kind": "Retrieval Offline Evaluation",
        "agent_quality_claim": False,
        "dataset_version": str(dataset.get("version", "")),
        "dataset_sha256": dataset_sha256,
        "dataset_content_sha256": dataset_content_sha256,
        "snapshot_dataset_sha256": dataset_sha256,
        "evaluation_run_id": str(snapshot.get("evaluation_run_id", "")),
        "snapshot_version": snapshot.get("snapshot_version"),
        "n_cases": len(dataset.get("cases", [])),
        "n_cases_with_anchors": n_cases_with_anchors,
        "n_anchors": sum(
            len(case.get("expected_evidence", []) or [])
            for case in dataset.get("cases", [])
        ),
        "n_queries": len(queries),
        "generation_rules": GENERATION_RULES,
        "queries": queries,
    }
    body["query_set_sha256"] = _sha256(_canonical(body))
    return body
