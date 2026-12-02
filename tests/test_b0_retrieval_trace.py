"""P1-1 / B-0：最小检索遥测的纯逻辑单测（不连数据库）。

用 stdlib unittest 编写，保证既能在无 conftest 的隔离 venv 里跑
（``python -m unittest tests.test_b0_retrieval_trace``），也能被 WSL 全量
pytest 收集。涉及真实 SQL 的测试在 ``test_b0_retrieval_db.py``，由用户在
WSL 连接 docurag_test 执行。

覆盖用户「测试先行」清单：默认关闭 / 开启不改变结果 / call_id 关联 /
多请求隔离 / 异常不泄漏 / top-k 稳定 / 模式区分 / 只读 / 不改快照。
"""
from __future__ import annotations

import hashlib
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.evaluation.agent_quality import retrieval_trace as rt

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "evaluation/results/agent_quality_aq-20261123-192908.json"


def _result(doc_id: int, chunk_id: int, score: float | None = 1.0):
    """构造轻量 SearchResult，不依赖数据库。"""
    from app.schemas.search import SearchResult

    return SearchResult(
        document_id=doc_id,
        title=f"doc-{doc_id}",
        chunk_id=chunk_id,
        page_start=1,
        page_end=1,
        content="BODY " * 3,
        score=score,
        retrieval_source="postgres_literal",
    )


class FakeCall:
    def __init__(self, call_id, name, arguments):
        self.call_id = call_id
        self.name = name
        self.arguments = arguments


class FakeToolResult:
    def __init__(self, output=None, status="success", elapsed_ms=1.0, error_type=None):
        self.output = output
        self.status = status
        self.elapsed_ms = elapsed_ms
        self.error_type = error_type


class TestTraceDefaults(unittest.TestCase):
    """1) Trace 默认关闭。"""

    def test_collector_disabled_by_default(self):
        collector = rt.TraceCollector()
        self.assertFalse(collector.enabled)
        self.assertFalse(collector.include_raw_query)
        collector.record(rt.RetrievalTrace(
            run_id="r1", case_id="c1", tool_call_id="t1",
            retrieval_mode="literal", document_id=58,
        ))
        self.assertEqual(collector.records(), [])

    def test_production_sink_is_none_by_default(self):
        # 生产装配不传 trace_sink；用源码级断言兜底（本环境可 import 时验证签名）。
        try:
            from app.agent.tool_executor import ToolExecutor
            from app.services.search_orchestrator import SearchOrchestrator
            import inspect
        except Exception as exc:  # pragma: no cover - 依赖缺失时跳过
            self.skipTest(f"production import unavailable: {exc}")
        self.assertIsNone(inspect.signature(ToolExecutor.__init__).parameters["trace_sink"].default)
        self.assertIsNone(inspect.signature(SearchOrchestrator.__init__).parameters["trace_sink"].default)


class TestTraceRedaction(unittest.TestCase):
    """5) 异常时 / 默认生产不泄漏敏感信息。"""

    def test_query_is_redacted_by_default(self):
        collector = rt.TraceCollector(enabled=True)
        sink = collector.sink
        sink.on_tool(
            FakeCall("call-1", "search_chunks", {
                "query": "SUPER SECRET QUERY about wavelet",
                "mode": "fts", "document_id": 58, "limit": 5,
            }),
            FakeToolResult(output=[{
                "document_id": 58, "chunk_id": 4739,
                "content": "SHOULD NOT LEAK PDF BODY",
                "api_key": "sk-SECRET-KEY",
                "reasoning": "MODEL PRIVATE REASONING",
            }]),
        )
        blob = json.dumps(collector.to_dicts(), ensure_ascii=False)
        self.assertNotIn("SUPER SECRET QUERY", blob)
        self.assertNotIn("SHOULD NOT LEAK PDF BODY", blob)
        self.assertNotIn("sk-SECRET-KEY", blob)
        self.assertNotIn("MODEL PRIVATE REASONING", blob)
        rec = collector.records()[0]
        self.assertIsNone(rec.query)
        self.assertEqual(rec.query_reference, rt.query_reference("SUPER SECRET QUERY about wavelet"))
        self.assertEqual(rec.returned_chunk_ids, (4739,))

    def test_raw_query_only_when_explicitly_enabled(self):
        collector = rt.TraceCollector(enabled=True, include_raw_query=True)
        collector.sink.on_tool(
            FakeCall("call-1", "search_chunks", {"query": "wavelet transform", "mode": "literal"}),
            FakeToolResult(output=[]),
        )
        self.assertEqual(collector.records()[0].query, "wavelet transform")

    def test_error_records_only_type_not_message(self):
        collector = rt.TraceCollector(enabled=True)
        sink = collector.sink
        sink.on_tool(
            FakeCall("call-x", "search_chunks", {
                "query": "anything", "mode": "hybrid",
                "document_id": 58, "limit": 5,
            }),
            FakeToolResult(output=None, status="execution_error", error_type="OperationalError"),
        )
        rec = collector.records()[0]
        self.assertEqual(rec.error_type, "OperationalError")
        self.assertEqual(rec.returned_chunk_ids, ())
        blob = json.dumps(collector.to_dicts(), ensure_ascii=False)
        self.assertNotIn("password=", blob)
        self.assertNotIn("connection string", blob)

    def test_sink_never_raises_into_production(self):
        class ExplodingCollector(rt.TraceCollector):
            def record(self, trace):
                raise RuntimeError("sink broken")
        sink = ExplodingCollector(enabled=True).sink
        # 两个入口都不得把异常抛回检索链路
        sink.on_tool(FakeCall("c", "search_chunks", {"query": "q"}), FakeToolResult())
        sink.on_fusion(request=None, plan=None, successful_results={}, response=None)


class TestTraceBinding(unittest.TestCase):
    """3) tool_call_id 关联；4) 多请求隔离。"""

    def test_binding_sets_run_case_call_ids(self):
        collector = rt.TraceCollector(enabled=True)
        with rt.trace_context(collector, run_id="run-A", case_id="c1-001", tool_call_id="t-9"):
            collector.sink.on_tool(
                FakeCall("t-9", "search_chunks", {"query": "wavelet", "mode": "literal", "limit": 5}),
                FakeToolResult(output=[{"document_id": 58, "chunk_id": 4739}]),
            )
        rec = collector.records()[0]
        self.assertEqual((rec.run_id, rec.case_id, rec.tool_call_id), ("run-A", "c1-001", "t-9"))

    def test_call_id_from_call_wins_over_context(self):
        collector = rt.TraceCollector(enabled=True)
        with rt.trace_context(collector, run_id="run-A", case_id="c1", tool_call_id="ctx-id"):
            collector.sink.on_tool(
                FakeCall("real-id", "search_chunks", {"query": "q", "mode": "fts"}),
                FakeToolResult(output=[]),
            )
        self.assertEqual(collector.records()[0].tool_call_id, "real-id")

    def test_two_collectors_are_isolated(self):
        a, b = rt.TraceCollector(enabled=True), rt.TraceCollector(enabled=True)
        with rt.trace_context(a, "run-A", "c1", "t1"):
            a.sink.on_tool(FakeCall("t1", "search_chunks", {"query": "q"}), FakeToolResult())
        with rt.trace_context(b, "run-B", "c2", "t2"):
            b.sink.on_tool(FakeCall("t2", "search_chunks", {"query": "q"}), FakeToolResult())
        self.assertEqual([r.run_id for r in a.records()], ["run-A"])
        self.assertEqual([r.run_id for r in b.records()], ["run-B"])

    def test_contextvar_isolated_across_threads(self):
        def run(run_id):
            collector = rt.TraceCollector(enabled=True)
            with rt.trace_context(collector, run_id, "c", "t"):
                collector.sink.on_tool(FakeCall("t", "search_chunks", {"query": "q"}), FakeToolResult())
            return collector.records()[0].run_id
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(run, ["run-A", "run-B"])), ["run-A", "run-B"])


class TestTraceFusionObservation(unittest.TestCase):
    """RRF 融合前后候选 / 排名可区分候选失败与排序失败。"""

    def test_on_fusion_records_pre_and_post(self):
        collector = rt.TraceCollector(enabled=True)
        literal = [_result(58, 1), _result(58, 2)]
        fts = [_result(58, 2), _result(58, 3)]

        class Req:
            query = "wavelet"
            document_id = 58
            limit = 2

        class Plan:
            retrievers = ("keyword_literal", "keyword_fts")

        class Resp:
            fusion_method = "rrf"
            results = [_result(58, 2), _result(58, 1)]

        with rt.trace_context(collector, "run-A", "c1", "t1"):
            collector.sink.on_fusion(
                request=Req(), plan=Plan(),
                successful_results={"keyword_literal": literal, "keyword_fts": fts},
                response=Resp(),
            )
        rec = collector.records()[0]
        self.assertEqual(rec.event, "fusion")
        self.assertEqual(rec.retrieval_mode, "hybrid")
        self.assertEqual(rec.fusion_method, "rrf")
        self.assertEqual(rec.pre_fusion_candidates["keyword_literal"], (1, 2))
        self.assertEqual(rec.pre_fusion_candidates["keyword_fts"], (2, 3))
        self.assertEqual(rec.post_fusion_chunk_ids, (2, 1))
        # 目标 chunk 3 只在融合前候选里，融合后被截断 → 排序/top-k 失败
        self.assertIn(3, rec.pre_fusion_candidates["keyword_fts"])
        self.assertNotIn(3, rec.post_fusion_chunk_ids)


class TestRealOrchestratorParity(unittest.TestCase):
    """2) 开启 Trace 不改变检索结果；7) 模式区分；6) top-k 稳定。"""

    def setUp(self):
        try:
            from app.services.search_orchestrator import SearchOrchestrator
            from app.services.search_router import SearchRequest
            from app.services.retrievers import Retriever
        except Exception as exc:  # pragma: no cover
            self.skipTest(f"orchestrator import unavailable: {exc}")
        self.SearchOrchestrator = SearchOrchestrator
        self.SearchRequest = SearchRequest

    class _Retriever:
        name = "stub"

        def __init__(self, hits):
            self._hits = hits
            self.name = "stub"

        def retrieve(self, query, *, document_id=None, limit=20, title=None, doi=None):
            return list(self._hits)[:limit]

    def _retrievers(self):
        return {
            "keyword_literal": self._Retriever([_result(58, 1), _result(58, 2), _result(58, 3)]),
            "keyword_fts": self._Retriever([_result(58, 3), _result(58, 4)]),
        }

    def test_trace_on_does_not_change_results(self):
        req = self.SearchRequest(query="wavelet", strategy="hybrid", document_id=58, limit=3)
        plain = self.SearchOrchestrator(self._retrievers()).execute(req)
        collector = rt.TraceCollector(enabled=True)
        traced = self.SearchOrchestrator(
            self._retrievers(), trace_sink=collector.sink
        ).execute(req)
        self.assertEqual(
            [r.chunk_id for r in plain.results],
            [r.chunk_id for r in traced.results],
        )
        self.assertEqual(plain.fusion_method, traced.fusion_method)
        self.assertEqual(plain.candidate_sources, traced.candidate_sources)
        # elapsed_ms 是两次独立执行的墙钟耗时，天然不等；比对确定性字段，
        # 校验「开启 Trace 不改变检索器执行状态/结果数/错误类型」。
        def deterministic(log):
            return [
                (e.retriever, e.status, e.result_count, e.error_type)
                for e in log
            ]
        self.assertEqual(
            deterministic(plain.execution_log),
            deterministic(traced.execution_log),
        )
        self.assertEqual(len(collector.records()), 1)
        self.assertEqual(collector.records()[0].event, "fusion")

    def test_rrf_stable_order_and_topk_boundary(self):
        from app.services.rrf_fusion import reciprocal_rank_fusion
        a = [_result(58, 1), _result(58, 2), _result(58, 3)]
        b = [_result(58, 3), _result(58, 4), _result(58, 5)]
        first = [r.chunk_id for r in reciprocal_rank_fusion({"a": a, "b": b}, limit=5)]
        second = [r.chunk_id for r in reciprocal_rank_fusion({"a": a, "b": b}, limit=5)]
        self.assertEqual(first, second)
        for k in (1, 2, 5, 20):
            got = [r.chunk_id for r in reciprocal_rank_fusion({"a": a, "b": b}, limit=k)]
            self.assertEqual(got, first[:k])

    def test_modes_are_distinguished(self):
        from app.services.search_router import SearchRouter
        router = SearchRouter()
        self.assertEqual(router.select(self.SearchRequest(query="x", strategy="literal")).retrievers,
                         ("keyword_literal",))
        self.assertEqual(router.select(self.SearchRequest(query="x", strategy="fts")).retrievers,
                         ("keyword_fts",))
        self.assertEqual(router.select(self.SearchRequest(query="x", strategy="hybrid")).retrievers,
                         ("keyword_literal", "keyword_fts"))
        collector = rt.TraceCollector(enabled=True)
        for mode in ("literal", "fts", "hybrid"):
            with rt.trace_context(collector, "r", "c", f"t-{mode}"):
                collector.sink.on_tool(
                    FakeCall(f"t-{mode}", "search_chunks", {"query": "x", "mode": mode}),
                    FakeToolResult(output=[]),
                )
        self.assertEqual([r.retrieval_mode for r in collector.records()],
                         ["literal", "fts", "hybrid"])


class TestReadOnlyAndSnapshot(unittest.TestCase):
    """8) 只读基准不执行写操作；9) 不修改 M6-B 快照。"""

    def test_read_only_guard_rejects_writes(self):
        from app.evaluation.agent_quality.b0_report import assert_read_only_statement
        for sql in ("SELECT 1", "WITH x AS (SELECT 1) SELECT * FROM x",
                    "EXPLAIN ANALYZE SELECT 1", "SET TRANSACTION READ ONLY",
                    "SHOW transaction_read_only"):
            assert_read_only_statement(sql)  # 不抛
        for sql in ("INSERT INTO chunks VALUES (1)", "UPDATE chunks SET content='x'",
                    "DELETE FROM documents", "CREATE TABLE t (id int)",
                    "DROP TABLE t", "ALTER TABLE chunks ADD COLUMN x int",
                    "TRUNCATE chunks", "VACUUM", "CREATE INDEX i ON chunks (content)"):
            with self.assertRaises(rt.ReadOnlyViolation):
                assert_read_only_statement(sql)

    def test_connection_guard_allows_driver_set_but_rejects_writes(self):
        from app.evaluation.agent_quality.b0_report import guard_write_statement
        # 连接初始化 SET / BEGIN / SELECT 不应被误伤。
        for sql in ("SET application_name = 'sqlalchemy'",
                    "SET client_encoding = 'UTF8'",
                    "BEGIN", "COMMIT", "SELECT 1",
                    "SHOW transaction_read_only"):
            guard_write_statement(sql)  # 不抛
        # 写 / DDL / 多语句仍被拒绝。
        for sql in ("INSERT INTO chunks VALUES (1)",
                    "UPDATE chunks SET content='x'",
                    "DROP TABLE chunks",
                    "SELECT 1; DELETE FROM chunks"):
            with self.assertRaises(rt.ReadOnlyViolation):
                guard_write_statement(sql)

    def test_snapshot_bytes_unchanged_by_offline_generation(self):
        from app.evaluation.agent_quality import b0_queries
        before = hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest()
        dataset = json.loads((ROOT / "evaluation/questions/v2/agent_quality_v2.json").read_text(encoding="utf-8"))
        snap = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
        b0_queries.build_query_set(dataset, snap)  # 纯内存
        after = hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest()
        self.assertEqual(before, after)
        self.assertEqual(before[:8], "00ed2cdb")  # M6-B 冻结字节口径


class TestTraceSerialisation(unittest.TestCase):
    def test_to_dicts_and_jsonl_roundtrip(self):
        collector = rt.TraceCollector(enabled=True)
        with rt.trace_context(collector, "r", "c", "t"):
            collector.sink.on_tool(
                FakeCall("t", "search_chunks", {"query": "wavelet", "mode": "literal", "limit": 5}),
                FakeToolResult(output=[{"document_id": 58, "chunk_id": 1}]),
            )
        dicts = collector.to_dicts()
        self.assertEqual(len(dicts), 1)
        self.assertEqual(dicts[0]["returned_chunk_ids"], [1])
        self.assertEqual(dicts[0]["returned_chunk_ranks"], [1])
        lines = collector.to_json_lines().strip().splitlines()
        self.assertEqual(json.loads(lines[0])["tool_call_id"], "t")


if __name__ == "__main__":
    unittest.main()
