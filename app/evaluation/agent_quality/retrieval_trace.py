"""P1-1 / B-0：评估层最小检索遥测（可选、默认关闭、不改变检索结果）。

设计边界（对应 B-0 任务书第四节）：

* **只存在于评估层**。本模块不参与生产检索链路；生产对象（``ToolExecutor`` /
  ``SearchOrchestrator``）只接受一个可选的 ``trace_sink``，默认 ``None`` 时
  一行遥测代码都不执行，返回结构与原来完全一致。
* **不修改正式 API 返回字段**。Trace 走旁路 collector，不进 ``/agent/query``
  响应、不进 M6-B 快照结构。
* **不记录 PDF 正文 / API Key / 模型 reasoning**。``TraceSink.on_tool`` 只从
  工具输出里抽取 ``chunk_id`` 等数值定位字段重建记录；异常只保留类型名。
* **默认不输出原始查询词**。``query`` 仅在评估侧显式
  ``include_raw_query=True`` 时写入；生产/默认路径只有受控的
  ``query_reference``（稳定哈希）。
* **多请求隔离**。``trace_context`` 用 ``contextvars`` 绑定
  ``(collector, run_id, case_id, tool_call_id)``，线程/协程之间互不串扰。
* **RRF 融合前后都记**。``on_fusion`` 记录融合前各路候选与融合后排名，
  用于区分 Candidate 失败与 Ranking 失败。

``TraceSink`` 的两个入口各自吞掉所有异常：遥测组件故障绝不能把一次检索
变成 ``execution_error``，这是「开启后不改变检索结果」的硬保证。
"""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Iterator


class ReadOnlyViolation(RuntimeError):
    """只读基准中检测到写语句 / DDL，必须立即中止。"""


@dataclass(frozen=True)
class CandidateTrace:
    run_id: str = ""
    case_id: str = ""
    query_id: str | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    document_id: int | None = None
    chunk_id: int | None = None
    page_start: int | None = None
    page_end: int | None = None
    retrieval_source: str | None = None
    retrieval_mode: str | None = None
    rank_within_query: int | None = None
    raw_score: float | None = None
    score_type: str | None = None
    fusion_method: str | None = None
    fallback_reason: str | None = None
    candidate_action: str | None = None
    candidate_action_reason: str | None = None
    stage: str = "tool_output"


# ---------------------------------------------------------------------------
# 记录结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RetrievalTrace:
    """一次检索（或一次融合）的可审计记录。

    字段覆盖 B-0 任务书要求：run_id / case_id / tool_call_id /
    retrieval_mode / document_id / query(受控) / limit /
    returned_chunk_ids / returned_chunk_ranks / elapsed_ms / error_type，
    外加 RRF 的融合前后快照。
    """

    run_id: str = ""
    case_id: str = ""
    tool_call_id: str = ""
    retrieval_mode: str = "literal"
    document_id: int | None = None
    query: str | None = None
    query_reference: str = ""
    limit: int | None = None
    returned_chunk_ids: tuple[int, ...] = ()
    returned_chunk_ranks: tuple[int, ...] = ()
    elapsed_ms: float = 0.0
    error_type: str | None = None
    status: str | None = None
    tool_name: str | None = None
    event: str = "retrieval"
    fusion_method: str | None = None
    pre_fusion_candidates: dict[str, tuple[int, ...]] | None = None
    post_fusion_chunk_ids: tuple[int, ...] | None = None
    post_fusion_ranks: tuple[int, ...] | None = None
    fallback: bool = False
    fallback_reason: str | None = None
    extra_sql_count: int | None = None
    result_count: int | None = None

    def to_dict(self) -> dict:
        data = asdict(self)
        # tuple -> list，保证 JSON 可序列化且结构稳定。
        for key in (
            "returned_chunk_ids",
            "returned_chunk_ranks",
            "post_fusion_chunk_ids",
            "post_fusion_ranks",
        ):
            if data[key] is not None:
                data[key] = list(data[key])
        if data["pre_fusion_candidates"] is not None:
            data["pre_fusion_candidates"] = {
                name: list(ids)
                for name, ids in data["pre_fusion_candidates"].items()
            }
        return data


def query_reference(query: str | None) -> str:
    """受控查询引用：稳定短哈希，不泄露原始查询词。"""

    digest = hashlib.sha256((query or "").encode("utf-8")).hexdigest()
    return f"qr-{digest[:12]}"


# ---------------------------------------------------------------------------
# 上下文绑定（多请求隔离）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Binding:
    collector: "TraceCollector"
    run_id: str
    case_id: str
    tool_call_id: str


_BINDING: ContextVar[_Binding | None] = ContextVar(
    "docurag_b0_trace_binding", default=None
)


def current_binding() -> _Binding | None:
    return _BINDING.get()


@contextmanager
def trace_context(
    collector: "TraceCollector",
    run_id: str,
    case_id: str,
    tool_call_id: str,
) -> Iterator["TraceCollector"]:
    """把一次请求绑定到独立 collector；退出后自动解绑。"""

    token = _BINDING.set(
        _Binding(collector, run_id, case_id, tool_call_id)
    )
    try:
        yield collector
    finally:
        _BINDING.reset(token)


# ---------------------------------------------------------------------------
# Collector
# ---------------------------------------------------------------------------


class TraceCollector:
    """收集 Trace 记录。默认关闭（``enabled=False``）。"""

    def __init__(
        self,
        *,
        enabled: bool = False,
        include_raw_query: bool = False,
    ) -> None:
        self.enabled = enabled
        self.include_raw_query = include_raw_query
        self._records: list[RetrievalTrace] = []
        self._candidate_records: list[CandidateTrace] = []
        self._sink: TraceSink | None = None

    @property
    def sink(self) -> "TraceSink":
        if self._sink is None:
            self._sink = TraceSink(self)
        return self._sink

    def record(self, trace: RetrievalTrace) -> None:
        """关闭的 collector 静默丢弃；开启的按追加顺序保存。"""

        if not self.enabled:
            return
        self._records.append(trace)

    def records(self) -> list[RetrievalTrace]:
        return list(self._records)

    def candidate_records(self) -> list[CandidateTrace]:
        return list(self._candidate_records)

    def clear(self) -> None:
        self._records.clear()
        self._candidate_records.clear()

    def to_dicts(self) -> list[dict]:
        return [item.to_dict() for item in self._records]

    def to_json_lines(self) -> str:
        return "".join(
            json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n"
            for item in self.to_dicts()
        )


# ---------------------------------------------------------------------------
# Sink（生产侧唯一可见的接口，duck typing）
# ---------------------------------------------------------------------------


def _chunk_ids(value: Any) -> tuple[int, ...]:
    """从检索输出中只抽取 chunk_id，绝不整段序列化工具输出。"""

    if isinstance(value, dict):
        items: list[Any] = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return ()

    ids: list[int] = []
    for item in items:
        if isinstance(item, dict):
            candidate = item.get("chunk_id")
        else:
            candidate = getattr(item, "chunk_id", None)
        if isinstance(candidate, int) and not isinstance(candidate, bool):
            ids.append(candidate)
    return tuple(ids)


def _ranks(n: int) -> tuple[int, ...]:
    return tuple(range(1, n + 1))


class TraceSink:
    """生产侧调用的遥测出口。所有异常都在内部吞掉。"""

    def __init__(self, collector: TraceCollector) -> None:
        self._collector = collector

    def _binding(self) -> _Binding:
        return current_binding() or _Binding(self._collector, "", "", "")

    def _query_fields(self, query: str | None) -> tuple[str | None, str]:
        raw = query if self._collector.include_raw_query else None
        return raw, query_reference(query)

    def on_selection(self, results: Any, selected: Any, *, max_evidence: int = 10, ranked: bool | None = None) -> None:
        """Record final per-occurrence outcomes without changing the selection."""
        try:
            if not self._collector.enabled:
                return
            binding = self._binding()
            from app.agent.evidence import AgentEvidence
            chosen = {(x.document_id, x.chunk_id): x for x in selected}
            seen: dict[tuple, tuple[str, int]] = {}
            owners: dict[tuple, tuple[str, int]] = {}
            occurrences = []
            for result in results:
                if result.status != "success" or result.name not in {"search_chunks", "get_evidence"}:
                    continue
                rows = result.output if result.name == "search_chunks" else [result.output]
                if not isinstance(rows, list):
                    continue
                for rank, item in enumerate(rows, 1):
                    if not isinstance(item, dict): continue
                    key = (item.get("document_id"), item.get("chunk_id"))
                    if key[0] is None or key[1] is None: continue
                    locator = (str(result.call_id), rank)
                    is_exact = result.name == "get_evidence"
                    try:
                        validated = AgentEvidence.model_validate({k: item.get(k) for k in AgentEvidence.model_fields})
                        valid = validated.page_end >= validated.page_start
                    except Exception:
                        valid = False
                    duplicate = key in seen
                    if valid and not duplicate: seen[key] = locator; owners[key] = locator
                    elif valid and is_exact and owners.get(("exact", key)) is None:
                        owners[key] = locator
                    if valid and is_exact: owners[("exact", key)] = locator
                    occurrences.append((result, item, rank, key, locator, duplicate, is_exact, valid))
            for result, item, rank, key, locator, duplicate, is_exact, valid in occurrences:
                if not valid:
                    action, reason = "rejected", "invalid_evidence_fields"
                elif key not in chosen:
                    action, reason = "rejected", ("capacity_or_early_return" if ranked is False else "capacity_exact_priority_and_input_order" if ranked is True and len(selected) >= max_evidence else "not_in_final_evidence")
                elif locator == owners[key]:
                    action = "exact_read_override" if is_exact and duplicate else "admitted"
                    reason = "exact_read_payload" if is_exact else "selected_payload"
                elif is_exact:
                    action, reason = "deduplicated", "subsequent_exact_read"
                elif duplicate:
                    action, reason = "deduplicated", "same_document_chunk"
                elif owners.get(("exact", key)):
                    action, reason = "replaced", "exact_read_payload_selected"
                else:
                    action, reason = "deduplicated", "same_document_chunk"
                call_id = str(result.call_id)
                matching = next((i for i, event in enumerate(self._collector._candidate_records)
                    if event.stage == "tool_output" and event.tool_call_id == call_id
                    and event.run_id == binding.run_id and event.case_id == binding.case_id
                    and event.chunk_id == key[1] and event.document_id == key[0]
                    and (event.rank_within_query == rank or result.name == "get_evidence")
                    and event.candidate_action is None), None)
                if matching is None:
                    event = CandidateTrace(run_id=binding.run_id, case_id=binding.case_id,
                        query_id=call_id if result.name == "search_chunks" else None, tool_call_id=call_id,
                        tool_name=result.name, document_id=key[0], chunk_id=key[1],
                        page_start=item.get("page_start"), page_end=item.get("page_end"),
                        retrieval_source=item.get("retrieval_source"),
                        rank_within_query=rank if result.name == "search_chunks" else None)
                    self._collector._candidate_records.append(replace(event, candidate_action=action, candidate_action_reason=reason))
                else:
                    event = self._collector._candidate_records[matching]
                    self._collector._candidate_records[matching] = replace(event, candidate_action=action, candidate_action_reason=reason)
        except Exception:
            return

    def on_tool(self, call: Any, result: Any) -> None:
        """记录「工具返回」层：参数 + 返回 chunk + 状态 + 耗时。"""

        try:
            binding = self._binding()
            arguments = getattr(call, "arguments", None) or {}
            if not isinstance(arguments, dict):
                arguments = {}

            query = arguments.get("query")
            raw_query, reference = self._query_fields(
                query if isinstance(query, str) else None
            )
            ids = _chunk_ids(getattr(result, "output", None))

            # call 上的 call_id 优先于上下文绑定：保证与实际工具调用一致。
            call_id = getattr(call, "call_id", None) or binding.tool_call_id
            mode = arguments.get("mode") or "literal"
            document_id = arguments.get("document_id")
            limit = arguments.get("limit")

            self._collector.record(
                RetrievalTrace(
                    run_id=binding.run_id,
                    case_id=binding.case_id,
                    tool_call_id=str(call_id or ""),
                    retrieval_mode=str(mode),
                    document_id=(
                        document_id
                        if isinstance(document_id, int)
                        and not isinstance(document_id, bool)
                        else None
                    ),
                    query=raw_query,
                    query_reference=reference,
                    limit=(
                        limit
                        if isinstance(limit, int)
                        and not isinstance(limit, bool)
                        else None
                    ),
                    returned_chunk_ids=ids,
                    returned_chunk_ranks=_ranks(len(ids)),
                    elapsed_ms=float(getattr(result, "elapsed_ms", 0.0) or 0.0),
                    error_type=getattr(result, "error_type", None),
                    status=getattr(result, "status", None),
                    tool_name=getattr(call, "name", None),
                    event="retrieval",
                )
            )
            if self._collector.enabled and getattr(result, "status", None) == "success" and getattr(call, "name", None) in {"search_chunks", "get_evidence"}:
                rows = getattr(result, "output", None)
                rows = rows if isinstance(rows, list) else ([rows] if isinstance(rows, dict) else [])
                fallback = next((r for r in reversed(self._collector._records) if r.event == "fallback" and r.run_id == binding.run_id and r.case_id == binding.case_id and r.tool_call_id == str(call_id)), None)
                fusion = next((r for r in reversed(self._collector._records) if r.event == "fusion" and r.run_id == binding.run_id and r.case_id == binding.case_id and r.tool_call_id == str(call_id)), None)
                for rank, item in enumerate(rows, 1):
                    if not isinstance(item, dict):
                        continue
                    source = item.get("retrieval_source")
                    actual_mode = ("fts" if fallback else (arguments.get("mode") or "literal")) if call.name == "search_chunks" else None
                    method = fusion.fusion_method if fusion else None
                    score = item.get("score")
                    score = float(score) if isinstance(score, (float, int)) and not isinstance(score, bool) else None
                    score_type = None
                    if score is not None:
                        if method == "rrf": score_type = "rrf"
                        elif actual_mode == "literal" and source == "postgres_literal": score_type = "literal_constant"
                        elif actual_mode == "fts" and source == "postgres_fts": score_type = "fts_rank"
                        elif actual_mode == "hybrid" and fusion and not method and source == "postgres_literal": score_type = "literal_constant"
                        elif actual_mode == "hybrid" and fusion and not method and source == "postgres_fts": score_type = "fts_rank"
                    if score_type is None:
                        score = None
                    self._collector._candidate_records.append(CandidateTrace(
                        run_id=binding.run_id, case_id=binding.case_id, query_id=str(call_id) if call.name == "search_chunks" else None,
                        tool_call_id=str(call_id), tool_name=call.name, document_id=item.get("document_id"), chunk_id=item.get("chunk_id"),
                        page_start=item.get("page_start"), page_end=item.get("page_end"),
                        retrieval_source=source, retrieval_mode=actual_mode,
                        rank_within_query=rank if getattr(call, "name", None) == "search_chunks" else None,
                        raw_score=score, score_type=score_type, fusion_method=method,
                        fallback_reason=fallback.fallback_reason if fallback else None,
                    ))
        except Exception:
            # 遥测故障不得影响检索结果 / 工具执行状态。
            return

    def on_fusion(
        self,
        *,
        request: Any,
        plan: Any,
        successful_results: Any,
        response: Any,
    ) -> None:
        """记录 RRF 融合前各路候选 + 融合后排名。"""

        try:
            binding = self._binding()
            candidates: dict[str, tuple[int, ...]] = {}
            if isinstance(successful_results, dict):
                for name, hits in successful_results.items():
                    candidates[str(name)] = _chunk_ids(hits)
                    if self._collector.enabled:
                        for rank, hit in enumerate(hits, 1):
                            score = getattr(hit, "score", None)
                            score = float(score) if isinstance(score, (int, float)) and not isinstance(score, bool) else None
                            source = getattr(hit, "retrieval_source", None)
                            kind = ("literal_constant" if source == "postgres_literal" else "fts_rank" if source == "postgres_fts" else None) if score is not None else None
                            self._collector._candidate_records.append(CandidateTrace(
                                run_id=binding.run_id, case_id=binding.case_id,
                                query_id=binding.tool_call_id, tool_call_id=binding.tool_call_id,
                                tool_name="search_chunks",
                                document_id=getattr(hit, "document_id", None), chunk_id=getattr(hit, "chunk_id", None),
                                page_start=getattr(hit, "page_start", None), page_end=getattr(hit, "page_end", None),
                                retrieval_source=source, retrieval_mode="hybrid", rank_within_query=rank,
                                raw_score=score, score_type=kind, stage="pre_fusion:" + str(name)))

            post_ids = _chunk_ids(getattr(response, "results", None))
            request_query = getattr(request, "query", None)
            raw_query, reference = self._query_fields(
                request_query if isinstance(request_query, str) else None
            )
            document_id = getattr(request, "document_id", None)
            limit = getattr(request, "limit", None)
            retrievers = getattr(plan, "retrievers", None) or ()
            mode = (
                "hybrid"
                if len(candidates) >= 2
                else str(getattr(request, "strategy", None) or "literal")
            )

            self._collector.record(
                RetrievalTrace(
                    run_id=binding.run_id,
                    case_id=binding.case_id,
                    tool_call_id=binding.tool_call_id,
                    retrieval_mode=mode,
                    document_id=(
                        document_id
                        if isinstance(document_id, int)
                        and not isinstance(document_id, bool)
                        else None
                    ),
                    query=raw_query,
                    query_reference=reference,
                    limit=(
                        limit
                        if isinstance(limit, int)
                        and not isinstance(limit, bool)
                        else None
                    ),
                    returned_chunk_ids=post_ids,
                    returned_chunk_ranks=_ranks(len(post_ids)),
                    elapsed_ms=float(
                        sum(
                            float(getattr(entry, "elapsed_ms", 0.0) or 0.0)
                            for entry in (getattr(response, "execution_log", None) or [])
                        )
                    ),
                    tool_name="search_chunks" if retrievers else None,
                    event="fusion",
                    fusion_method=getattr(response, "fusion_method", None),
                    pre_fusion_candidates=candidates or None,
                    post_fusion_chunk_ids=post_ids or None,
                    post_fusion_ranks=_ranks(len(post_ids)) or None,
                )
            )
        except Exception:
            return
