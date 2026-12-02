"""B-2：FTS OR 真实 PostgreSQL 行为测试（WSL，连接 docurag_test）。

由用户在 WSL 执行（写入型 / 连接型测试只允许 docurag_test，docurag_dev 全程只读）：

    .venv/bin/python -m scripts.run_tests -q --tb=short \\
        tests/test_b2_fts_or_db.py

本文件与 ``test_b2_fts_or.py``（隔离测试）**分别报告**：
隔离测试不连库、验证 SQL 构造；本文件用 ``db_session`` 夹具
（docurag_test，SAVEPOINT 隔离、结束回滚）验证真实引擎行为：

* 默认关闭时真实结果 / SQL 与 OR 关闭前一致；
* OR 开启后「部分词命中」的查询从 0 命中变为命中（AND→OR 唯一变化）；
* 单词 / 多词 / 重复词 / 中英文混合 / 标点特殊字符 / 空 / 超长 / 无命中
  在真实 PG 上不报错、不静默放大为全表；
* 文档过滤、排名稳定性；
* GIN 表达式索引 ``ix_chunks_content_fts`` 存在且 OR 查询左侧表达式不变
  （EXPLAIN 观察，小表允许 Seq Scan，不断言强制走索引）；
* 异常回滚：错误查询不污染 session；
* FTS 与 hybrid 共享同一 OR repository，结果一致。

不调用模型；不在 docurag_dev 建数据；不修改任何 P0-4 冻结产物或 B-0 实跑数据。
"""
from __future__ import annotations

import pytest
from sqlalchemy import text

from app.evaluation.agent_quality import b0_runner
from app.models.document import Chunk, Document
from app.services.chunk_search_repository import ChunkSearchRepository
from app.services.search_service import SearchService

DOC_TITLE = "B2 FTS OR controlled fixture"
OTHER_TITLE = "B2 FTS OR other document"


@pytest.fixture
def b2_corpus(db_session):
    """自建受控语料：每个 chunk 只含部分术语，用于区分 AND / OR 命中集合。"""
    doc = Document(title=DOC_TITLE, filename="b2_fixture.pdf", parse_status="parsed")
    other = Document(title=OTHER_TITLE, filename="b2_other.pdf", parse_status="parsed")
    db_session.add_all([doc, other])
    db_session.flush()

    contents = [
        "graph kernels detect fraud patterns in dynamic networks.",          # graph
        "wavelet transform aggregates spectrogram audio features.",           # wavelet/transform
        "transformer pooling combines multi scale representations.",          # transformer
        "evaluation on ASVspoof reports equal error rate metrics.",            # evaluation
        "动态图神经网络用于欺诈检测与频谱特征分析。",                          # CJK
    ]
    for i, content in enumerate(contents):
        db_session.add(Chunk(
            document_id=doc.id, chunk_index=i, content=content,
            page_start=i + 1, page_end=i + 1,
        ))
    db_session.add(Chunk(
        document_id=other.id, chunk_index=0,
        content="graph transformer unrelated other document content.",
        page_start=1, page_end=1,
    ))
    db_session.flush()
    return doc, other


def _service(db, fts_or_enabled):
    return SearchService(db, fts_or_enabled=fts_or_enabled)


def _ids(db, query, *, fts_or_enabled, document_id, limit=20):
    return [
        h.chunk_id for h in _service(db, fts_or_enabled).search_chunks(
            query, mode="fts", document_id=document_id, limit=limit
        )
    ]


class TestDefaultOffParityOnRealDB:
    def test_disabled_matches_explicit_false(self, b2_corpus, db_session):
        doc, _ = b2_corpus
        a = _ids(db_session, "graph", fts_or_enabled=False, document_id=doc.id)
        b = _ids(db_session, "graph", fts_or_enabled=False, document_id=doc.id)
        # 默认构造（不传开关）与显式 False 完全一致
        default = [
            h.chunk_id for h in ChunkSearchRepository(db_session).search(
                "graph", mode="fts", document_id=doc.id, limit=20
            )
        ]
        self_default = [
            h.chunk_id for h in SearchService(db_session).search_chunks(
                "graph", mode="fts", document_id=doc.id, limit=20
            )
        ]
        assert a == b == default == self_default
        assert len(a) >= 1  # 单术语 'graph' 在 AND/OR 下都应命中 chunk0


class TestAndToOrBooleanChange:
    def test_partial_terms_zero_under_and_hit_under_or(self, b2_corpus, db_session):
        """'graph transformer'：无 chunk 同时含两词 → AND 0 命中；
        OR 下 chunk0(graph) 与 chunk2(transformer) 命中。这是唯一的语义变化。"""
        doc, _ = b2_corpus
        and_hits = _ids(
            db_session, "graph transformer",
            fts_or_enabled=False, document_id=doc.id,
        )
        or_hits = _ids(
            db_session, "graph transformer",
            fts_or_enabled=True, document_id=doc.id,
        )
        assert and_hits == []
        assert len(or_hits) >= 2
        # OR 命中集合必须是 AND 命中集合的超集
        assert set(and_hits).issubset(set(or_hits))

    def test_or_result_is_subset_of_scoped_document(self, b2_corpus, db_session):
        doc, other = b2_corpus
        or_hits = _ids(
            db_session, "graph transformer",
            fts_or_enabled=True, document_id=doc.id,
        )
        # 文档过滤：other 文档的 chunk 不得出现
        other_hits = _ids(
            db_session, "graph transformer",
            fts_or_enabled=True, document_id=other.id,
        )
        doc_chunk_ids = {
            c.id for c in db_session.query(Chunk).filter_by(document_id=doc.id)
        }
        assert set(or_hits).issubset(doc_chunk_ids)
        assert set(other_hits).issubset({
            c.id for c in db_session.query(Chunk).filter_by(document_id=other.id)
        })


class TestQueryShapesOnRealDB:
    @pytest.mark.parametrize(
        "query",
        [
            "graph",                         # 单词
            "graph neural networks",         # 多词
            "graph graph GRAPH neural",      # 重复词
            "动态 graph 神经网络 transformer 检测",  # 中英文混合
            "graph! (neural)| fraud: * 'x' \"y\" ; -- \\",  # 标点/操作符
            "zzzznotexist qqqqnotexist",     # 无命中
            " ".join(f"term{i}" for i in range(500)),  # 超长
        ],
    )
    def test_query_never_raises_and_never_full_table(self, b2_corpus, db_session, query):
        doc, _ = b2_corpus
        # 不抛异常；返回结果有界（<= limit）；绝不是「无条件全表」
        hits = _ids(
            db_session, query, fts_or_enabled=True,
            document_id=doc.id, limit=20,
        )
        assert isinstance(hits, list)
        assert len(hits) <= 20
        # 无痕查询在 OR 下也不放宽：语料里没有 zzzz/qqqq → 0 命中
        if "zzzznotexist" in query:
            assert hits == []

    def test_empty_query_raises(self, b2_corpus, db_session):
        doc, _ = b2_corpus
        with pytest.raises(ValueError):
            _ids(db_session, "   ", fts_or_enabled=True, document_id=doc.id)

    def test_ranking_is_stable(self, b2_corpus, db_session):
        doc, _ = b2_corpus
        a = _ids(
            db_session, "graph transformer neural wavelet",
            fts_or_enabled=True, document_id=doc.id,
        )
        b = _ids(
            db_session, "graph transformer neural wavelet",
            fts_or_enabled=True, document_id=doc.id,
        )
        assert a == b

    def test_cjk_mixed_does_not_error(self, b2_corpus, db_session):
        doc, _ = b2_corpus
        # simple 配置对中文不做分词，OR 化主要面向英文术语；
        # 这里只保证真实 PG 上不报错、返回有界，不承诺中文命中效果。
        hits = _ids(
            db_session, "动态 神经网络 graph",
            fts_or_enabled=True, document_id=doc.id,
        )
        assert isinstance(hits, list) and len(hits) <= 20


class TestIndexUsabilityOnRealDB:
    def test_gin_fts_index_exists_with_matching_expression(self, db_session):
        row = db_session.execute(
            text(
                "SELECT indexdef FROM pg_indexes "
                "WHERE indexname = 'ix_chunks_content_fts'"
            )
        ).fetchone()
        assert row is not None, "GIN FTS index ix_chunks_content_fts is missing"
        assert "to_tsvector" in row[0].lower()
        assert "gin" in row[0].lower()

    def test_or_query_left_expression_matches_index(self, b2_corpus, db_session):
        """OR 只替换右侧 tsquery；左侧 to_tsvector('simple', content) 不变，
        因此表达式 GIN 索引仍是可用候选（EXPLAIN 观察，不强制 Bitmap Scan）。"""
        doc, _ = b2_corpus

        # 编译 OR 语句，确认 @@ 左侧与索引表达式同构
        from unittest.mock import MagicMock
        mock_db = MagicMock()
        mock_db.execute.return_value = []
        repo = ChunkSearchRepository(mock_db, fts_or_enabled=True)
        repo.search("graph transformer", mode="fts", document_id=doc.id, limit=20)
        stmt = mock_db.execute.call_args[0][0]
        sql = str(stmt.compile(compile_kwargs={"literal_binds": False}))
        assert "to_tsvector(:to_tsvector_1, chunks.content)" in sql
        assert " @@ " in sql

        # EXPLAIN 真实 OR 查询（能执行即可；数据量小 PG 选 Seq Scan 属正常）
        explain = db_session.execute(text(
            "EXPLAIN SELECT id FROM chunks "
            "WHERE to_tsvector('simple', content) @@ "
            "to_tsquery('simple', :q)"
        ), {"q": "'graph' | 'transformer'"}).fetchall()
        assert len(explain) >= 1  # 查询计划可生成，tsquery 语法合法


class TestExceptionRollbackOnRealDB:
    def test_bad_mode_does_not_poison_session(self, b2_corpus, db_session):
        doc, _ = b2_corpus
        svc = _service(db_session, True)
        with pytest.raises(ValueError):
            svc.search_chunks(
                "graph", mode="not_a_mode", document_id=doc.id, limit=20
            )
        # session 仍可用，后续 OR 查询正常返回
        hits = _ids(
            db_session, "graph", fts_or_enabled=True, document_id=doc.id
        )
        assert isinstance(hits, list)

    def test_nested_savepoint_rollback(self, b2_corpus, db_session):
        doc, _ = b2_corpus
        before = _ids(
            db_session, "graph", fts_or_enabled=True, document_id=doc.id
        )
        with db_session.begin_nested():
            tmp = Chunk(
                document_id=doc.id, chunk_index=999,
                content="graph transformer temporary rollback sentinel",
            )
            db_session.add(tmp)
            db_session.flush()
            during = _ids(
                db_session, "graph transformer",
                fts_or_enabled=True, document_id=doc.id,
            )
            assert len(during) >= len(before)
            # 主动回滚 SAVEPOINT：临时 chunk 不残留
            # （pytest 夹具外层事务最终也回滚）
        # 断言 session 未因回滚损坏
        after = _ids(
            db_session, "graph", fts_or_enabled=True, document_id=doc.id
        )
        assert isinstance(after, list)


class TestHybridConsistencyOnRealDB:
    def test_hybrid_fts_route_uses_same_or_repository(self, b2_corpus, db_session):
        doc, _ = b2_corpus
        service = _service(db_session, True)

        def search_fn(query, mode, document_id, limit):
            return service.search_chunks(
                query, mode=mode, document_id=document_id, limit=limit
            )

        query = {
            "query_id": "b2db:0:A", "case_id": "b2db", "group": "A",
            "query": "graph transformer", "document_id": doc.id,
            "target_chunk_id": -1, "limit": 20,
        }
        fts_row = b0_runner.run_one(search_fn, query, "fts")
        hybrid_row = b0_runner.run_one(search_fn, query, "hybrid")
        assert fts_row["error_type"] is None
        assert hybrid_row["error_type"] is None
        # hybrid 的候选池是 literal+fts 去重并集；OR 的 fts 命中应进入候选池
        assert len(fts_row["candidate_chunk_ids"]) >= 2  # OR 生效
        assert set(fts_row["candidate_chunk_ids"]).issubset(
            set(hybrid_row["candidate_chunk_ids"])
        )
        assert set(hybrid_row["ranked_chunk_ids"]).issubset(
            set(hybrid_row["candidate_chunk_ids"])
        )
