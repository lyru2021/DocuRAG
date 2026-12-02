"""P1-1 / B-0：离线检索基准执行核心（DB 无关、可注入检索函数）。

设计边界（对应 B-0 任务书）：

* **不改变检索算法**。本模块只调用现有
  ``app.services.rrf_fusion.reciprocal_rank_fusion(k=60)`` 做 hybrid 融合，
  literal / fts 分别调用注入的 ``search_fn``，与生产链路同构。
* **一次取足 20，top-k 只做列表截断**。每个 (query, mode) 只发一次
  literal / fts 查询（hybrid 两次），``candidate_limit=20``；
  Recall@5/10/20 都是同一有序列表的截断，query / document_id / 语料不变。
* **两种 Recall 严格分离**。本模块产出的是 PostgreSQL Retrieval Recall
  （SQL 候选 / 排序），与 Agent Collected Evidence Recall（M6-B 54.2%）
  分母不同，绝不混为一谈。
* **证据池截断不可观测**。``pool_full`` 默认 False：离线 SQL 基准不经过
  Agent 的 ``collect_evidence(max_evidence=10)``，不能伪造该层观测。
* **不调用模型、不写数据库、不写文件**。``search_fn`` 由脚本注入；
  写文件 / 连接 DB 的活儿都在 ``scripts/run_b0_retrieval_benchmark.py``。

``search_fn(query, mode, document_id, limit) -> list[SearchResult]``：
``mode`` 只会是 ``"literal"`` 或 ``"fts"``；返回按该后端排序好的候选，
最多 ``limit`` 条。hybrid 由本模块分别取两路再融合，不复用地传 mode。
"""
from __future__ import annotations

from time import perf_counter
from typing import Callable

from app.evaluation.agent_quality.b0_queries import (
    CANDIDATE_LIMIT,
)
from app.services.rrf_fusion import reciprocal_rank_fusion

# 注入的检索函数：(query, mode, document_id, limit) -> list[SearchResult]
SearchFn = Callable[[str, str, int, int], list]

RRF_K = 60
LITERAL = "keyword_literal"
FTS = "keyword_fts"
MODES: tuple[str, ...] = ("literal", "fts", "hybrid")


def _chunk_ids(results: list) -> list[int]:
    """从 SearchResult 列表里抽 chunk_id，跳过 None，保持顺序。"""

    ids: list[int] = []
    for result in results:
        chunk_id = getattr(result, "chunk_id", None)
        if isinstance(chunk_id, int) and not isinstance(chunk_id, bool):
            ids.append(chunk_id)
    return ids


def _union_pre_fusion(literal_ids: list[int], fts_ids: list[int]) -> list[int]:
    """融合前候选池：两路去重并集，保序（literal 优先）。

    这就是 Candidate 层的可观测上界——目标 chunk 只有进了这个池，
    才谈得上被 RRF 排进 top-k。
    """

    ordered: list[int] = []
    seen: set[int] = set()
    for chunk_id in [*literal_ids, *fts_ids]:
        if chunk_id not in seen:
            seen.add(chunk_id)
            ordered.append(chunk_id)
    return ordered


def run_one(
    search_fn: SearchFn,
    query: dict,
    mode: str,
    *,
    pool_full: bool = False,
) -> dict:
    """执行单条 (query, mode)，产出一行实测记录。

    返回字段对齐 ``b0_report.build_report`` 的消费契约：
    ``query_id / group / mode / case_id / target_chunk_id /
    candidate_chunk_ids / ranked_chunk_ids / elapsed_ms / sql_queries /
    tool_calls / pool_full / error_type``。
    """

    if mode not in MODES:
        raise ValueError(f"unsupported benchmark mode: {mode}")

    limit = int(query.get("limit") or CANDIDATE_LIMIT)
    document_id = int(query["document_id"])
    text = str(query["query"])

    start = perf_counter()
    sql_queries = 0
    candidate_ids: list[int] = []
    ranked_ids: list[int] = []
    error_type: str | None = None

    try:
        if mode in ("literal", "fts"):
            hits = search_fn(text, mode, document_id, limit)
            sql_queries = 1
            candidate_ids = _chunk_ids(hits)
            ranked_ids = list(candidate_ids)
        else:
            literal_hits = search_fn(text, "literal", document_id, limit)
            fts_hits = search_fn(text, "fts", document_id, limit)
            sql_queries = 2
            literal_ids = _chunk_ids(literal_hits)
            fts_ids = _chunk_ids(fts_hits)
            candidate_ids = _union_pre_fusion(literal_ids, fts_ids)
            fused = reciprocal_rank_fusion(
                {LITERAL: literal_hits, FTS: fts_hits},
                k=RRF_K,
                limit=limit,
            )
            ranked_ids = _chunk_ids(fused)
    except Exception as exc:  # 单条失败不阻断整批，只记录类型
        error_type = type(exc).__name__

    elapsed_ms = (perf_counter() - start) * 1000.0

    return {
        "query_id": str(query["query_id"]),
        "group": str(query["group"]),
        "mode": mode,
        "case_id": str(query["case_id"]),
        "target_chunk_id": int(query["target_chunk_id"]),
        "candidate_chunk_ids": candidate_ids,
        "ranked_chunk_ids": ranked_ids,
        "elapsed_ms": elapsed_ms,
        "sql_queries": sql_queries,
        # hybrid 在生产里仍是 1 次工具调用（两个内部 Retriever 不单独计费）。
        "tool_calls": 1,
        "pool_full": bool(pool_full),
        "error_type": error_type,
    }


def run_query_set(
    search_fn: SearchFn,
    query_set: dict,
    *,
    modes: tuple[str, ...] = MODES,
    groups: tuple[str, ...] = ("A", "B", "C"),
    max_queries: int | None = None,
    on_progress: Callable[[int, int, dict], None] | None = None,
) -> list[dict]:
    """对固定查询集逐条 × 逐模式执行，返回全部实测行。

    ``max_queries`` 只用于冒烟（按查询集原序截断查询条数，模式仍全跑），
    正式基准不传。``on_progress(done, total, row)`` 用于脚本侧打印进度。
    """

    for mode in modes:
        if mode not in MODES:
            raise ValueError(f"unsupported benchmark mode: {mode}")
    for group in groups:
        if group not in ("A", "B", "C"):
            raise ValueError(f"unsupported group: {group}")

    queries = [
        q for q in query_set["queries"] if q["group"] in groups
    ]
    if max_queries is not None:
        queries = queries[:max_queries]

    total = len(queries) * len(modes)
    rows: list[dict] = []
    done = 0
    for query in queries:
        for mode in modes:
            row = run_one(search_fn, query, mode)
            rows.append(row)
            done += 1
            if on_progress is not None:
                on_progress(done, total, row)
    return rows
