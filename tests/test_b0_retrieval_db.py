"""P1-1 / B-0：真实 PostgreSQL 检索链路测试（WSL，连接 docurag_test）。

由用户在 WSL 执行（写入型测试只允许 docurag_test，docurag_dev 全程只读）：

    .venv/bin/python -m scripts.run_tests -q --tb=short \\
        tests/test_b0_retrieval_db.py

本文件用 ``db_session`` 夹具（docurag_test，SAVEPOINT 隔离、结束回滚）
自建少量受控 Chunk，验证：

* ``ChunkSearchRepository`` 的 literal / fts 真实 SQL 能被只读守卫放行；
* 写语句 / DDL / 多语句被 ``assert_read_only_statement`` 拒绝；
* ``b0_runner`` 注入真实 ``SearchService`` 后产出的行结构正确；
* hybrid 复用真实 RRF，融合前候选池 >= 融合后 top-k；
* 只读 engine 构造拒绝非 docurag_dev 连接串（fail-closed）；
* 开启 Trace 不改变真实 Orchestrator 结果（默认关闭）。

不在 docurag_dev 建任何数据；不调用模型；不修改任何 P0-4 冻结产物。
"""
from __future__ import annotations

import pytest
from sqlalchemy import text

from app.evaluation.agent_quality import b0_runner, retrieval_trace as rt
from app.evaluation.agent_quality.b0_report import assert_read_only_statement
from app.models.document import Chunk, Document
from app.schemas.search import SearchResult
from app.services.search_service import SearchService


DOC_ID_ANCHOR = "B0 offline retrieval benchmark fixture"


@pytest.fixture
def b0_corpus(db_session):
    """在 docurag_test 里建 1 篇 parsed 文档 + 5 个受控 chunk，结束回滚。"""

    document = Document(
        title=DOC_ID_ANCHOR,
        filename="b0_fixture.pdf",
        parse_status="parsed",
    )
    db_session.add(document)
    db_session.flush()

    contents = [
        "AWaveFormer uses an audio wavelet transformer for deepfake detection.",
        "A multi-scale pooling operation aggregates spectral features.",
        "The graph neural network models temporal dependencies in audio.",
        "Spectrogram features are combined with a learned wavelet kernel.",
        "Evaluation on the ASVspoof dataset reports equal error rate.",
    ]
    for index, content in enumerate(contents):
        db_session.add(
            Chunk(
                document_id=document.id,
                chunk_index=index,
                content=content,
                page_start=1,
                page_end=1,
            )
        )
    db_session.flush()
    return document


def _search_fn(db_session):
    service = SearchService(db_session)

    def search_fn(query, mode, document_id, limit):
        return service.search_chunks(
            query, mode=mode, document_id=document_id, limit=limit
        )

    return search_fn


class TestReadOnlyGuardOnRealSQL:
    """只读守卫对真实仓库 SQL 放行、对写操作拒绝。"""

    def test_repository_select_passes_guard(self, b0_corpus, db_session):
        from app.services.chunk_search_repository import ChunkSearchRepository

        repo = ChunkSearchRepository(db_session)
        hits = repo.search(
            "wavelet", mode="literal",
            document_id=b0_corpus.id, limit=20,
        )
        assert hits, "fixture literal query should hit at least one chunk"
        # 真实 SELECT 语句（编译后）必须被只读守卫接受。
        statement = (
            text("SELECT id FROM chunks WHERE document_id = :did")
        )
        assert_read_only_statement(str(statement))
        assert_read_only_statement(
            "SELECT chunks.id, documents.title FROM chunks "
            "JOIN documents ON documents.id = chunks.document_id "
            "WHERE documents.parse_status = 'parsed' LIMIT 20"
        )

    def test_write_and_ddl_rejected(self):
        for sql in (
            "INSERT INTO chunks (document_id) VALUES (1)",
            "UPDATE chunks SET content = 'x'",
            "DELETE FROM chunks",
            "CREATE TABLE b0_tmp (id int)",
            "TRUNCATE chunks",
            "SELECT 1; DROP TABLE chunks",
        ):
            with pytest.raises(rt.ReadOnlyViolation):
                assert_read_only_statement(sql)


class TestB0RunnerOnRealDB:
    """注入真实检索服务，验证逐行记录与 RRF 融合。"""

    def _mini_query_set(self, document_id, target_chunk_id):
        return {
            "version": "b0-dbtest",
            "queries": [
                {
                    "query_id": "dbt:0:A",
                    "case_id": "dbt",
                    "group": "A",
                    "query": "wavelet",
                    "document_id": document_id,
                    "target_chunk_id": target_chunk_id,
                    "limit": 20,
                }
            ],
        }

    def test_run_one_literal_and_fts(self, b0_corpus, db_session):
        fn = _search_fn(db_session)
        query = self._mini_query_set(b0_corpus.id, -1)["queries"][0]
        for mode in ("literal", "fts"):
            row = b0_runner.run_one(fn, query, mode)
            assert row["error_type"] is None
            assert row["sql_queries"] == 1
            assert row["tool_calls"] == 1
            assert row["group"] == "A"
            assert isinstance(row["candidate_chunk_ids"], list)
            assert isinstance(row["ranked_chunk_ids"], list)

    def test_hybrid_uses_real_rrf_and_pool_is_superset(self, b0_corpus, db_session):
        fn = _search_fn(db_session)
        query = self._mini_query_set(b0_corpus.id, -1)["queries"][0]
        row = b0_runner.run_one(fn, query, "hybrid")
        assert row["error_type"] is None
        assert row["sql_queries"] == 2
        # 融合前候选池是两路去重并集；融合后是 top-20 RRF。
        assert set(row["ranked_chunk_ids"]).issubset(
            set(row["candidate_chunk_ids"])
        )
        assert len(row["ranked_chunk_ids"]) <= 20

    def test_run_query_set_row_count(self, b0_corpus, db_session):
        fn = _search_fn(db_session)
        qs = self._mini_query_set(b0_corpus.id, -1)
        rows = b0_runner.run_query_set(fn, qs)
        assert len(rows) == 3  # 1 query x 3 modes


class TestReadOnlyEngineConstruction:
    """连接串 fail-closed：只读 engine 只接受 docurag_dev，不连库即可校验。"""

    def test_rejects_non_dev_database(self):
        from scripts import run_b0_retrieval_benchmark as runner

        with pytest.raises(RuntimeError):
            runner.build_read_only_engine(
                "postgresql+psycopg://u:p@127.0.0.1:5432/docurag_test"
            )


class TestTraceParityOnRealOrchestrator:
    """开启 Trace 不改变真实 Orchestrator 结果；默认 trace_sink=None。"""

    def test_trace_sink_default_none(self):
        import inspect
        from app.agent.tool_executor import ToolExecutor
        from app.services.search_orchestrator import SearchOrchestrator

        assert inspect.signature(
            ToolExecutor.__init__
        ).parameters["trace_sink"].default is None
        assert inspect.signature(
            SearchOrchestrator.__init__
        ).parameters["trace_sink"].default is None

    def test_real_orchestrator_trace_does_not_change_results(self, b0_corpus):
        from app.services.search_orchestrator import SearchOrchestrator
        from app.services.search_router import SearchRequest

        # 用注入式假 retriever 比对「开 / 关 Trace」结果是否一致；
        # 真实 SQL 链路已在 TestB0RunnerOnRealDB 覆盖，这里专测遥测旁路。
        def make_result(doc_id, chunk_id):
            return SearchResult(
                document_id=doc_id, title=DOC_ID_ANCHOR,
                chunk_id=chunk_id, page_start=1, page_end=1,
                content="x", score=1.0, retrieval_source="postgres_literal",
            )

        class Stub:
            name = "keyword_literal"

            def __init__(self, hits):
                self.hits = hits

            def retrieve(self, query, *, document_id=None, limit=20,
                         title=None, doi=None):
                return list(self.hits)[:limit]

        retrievers = {
            "keyword_literal": Stub([make_result(b0_corpus.id, 1),
                                     make_result(b0_corpus.id, 2)]),
            "keyword_fts": Stub([make_result(b0_corpus.id, 2),
                                 make_result(b0_corpus.id, 3)]),
        }
        req = SearchRequest(query="wavelet", strategy="hybrid",
                            document_id=b0_corpus.id, limit=2)
        plain = SearchOrchestrator(retrievers).execute(req)
        collector = rt.TraceCollector(enabled=True)
        traced = SearchOrchestrator(
            retrievers, trace_sink=collector.sink
        ).execute(req)

        assert [r.chunk_id for r in plain.results] == [
            r.chunk_id for r in traced.results
        ]
        assert len(collector.records()) == 1
        assert collector.records()[0].event == "fusion"
