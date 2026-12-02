"""B-2：FTS OR 查询策略的隔离测试（测试先行，不连数据库）。

用 stdlib unittest + SQLAlchemy 语句编译（mock db）验证：OR 词项构造、
特殊字符 / tsquery 操作符处理、空项 / 去重 / 超长 / 安全退化、参数绑定、
默认关闭行为一致、AND→OR 仅改布尔关系、literal 分支不动、索引表达式不变、
FTS 与 hybrid 一致性、只读守卫。

真实 PostgreSQL 行为（EXPLAIN 索引可用性、真实命中、异常回滚）在
``test_b2_fts_or_db.py``，由用户在 WSL 连接 docurag_test 执行。

先行阶段：``app.services.fts_query`` 与 ``fts_or_enabled`` 开关尚未实现，
本文件所有测试应 FAIL/ERROR（取证后再实现）。
"""
from __future__ import annotations

import inspect
import re
import unittest
from unittest.mock import MagicMock

from app.evaluation.agent_quality.b0_report import (
    assert_read_only_statement,
    guard_write_statement,
)
from app.services.chunk_search_repository import ChunkSearchRepository
from app.services.search_service import SearchService

TOKEN_RE = re.compile(r"^[a-z0-9]+$|^[\u4e00-\u9fff]+$")


def _compiled(db, query, mode="fts", *, fts_or_enabled=False, document_id=7, limit=20):
    """编译 Repository 生成的 SQL（mock db.execute 返回 []），返回 (sql, params)。"""
    db.execute.return_value = []
    repo = ChunkSearchRepository(db, fts_or_enabled=fts_or_enabled)
    repo.search(query, mode=mode, document_id=document_id, limit=limit)
    stmt = db.execute.call_args[0][0]
    compiled = stmt.compile(compile_kwargs={"literal_binds": False})
    return str(compiled), dict(compiled.params), repo


# ---------------------------------------------------------------------------
# 1) OR 词项构造纯函数
# ---------------------------------------------------------------------------


class TestOrQueryBuilder(unittest.TestCase):
    def _build(self, query):
        from app.services.fts_query import build_or_tsquery
        return build_or_tsquery(query)

    def test_single_word(self):
        plan = self._build("graph")
        self.assertTrue(plan.valid)
        self.assertEqual(plan.terms, ("graph",))
        self.assertEqual(plan.expression, "'graph'")

    def test_multi_word_is_or(self):
        plan = self._build("graph neural networks")
        self.assertTrue(plan.valid)
        self.assertEqual(plan.terms, ("graph", "neural", "networks"))
        self.assertEqual(plan.expression, "'graph' | 'neural' | 'networks'")

    def test_duplicate_terms_deterministic_dedup(self):
        plan = self._build("graph graph GRAPH neural Neural neural")
        self.assertEqual(plan.terms, ("graph", "neural"))
        self.assertEqual(plan.expression, "'graph' | 'neural'")
        self.assertEqual(self._build("neural graph").terms, ("neural", "graph"))

    def test_cjk_and_mixed(self):
        plan = self._build("动态 graph 神经网络 transformer 检测")
        self.assertTrue(plan.valid)
        for term in plan.terms:
            self.assertRegex(term, TOKEN_RE)
        self.assertIn("'graph'", plan.expression)
        self.assertIn("'transformer'", plan.expression)

    def test_special_chars_and_tsquery_operators_stripped(self):
        plan = self._build("a|b & c! (d): 'e' \"f\" ; DROP -- \\ * <-> graph")
        self.assertTrue(plan.valid)
        for term in plan.terms:
            self.assertRegex(term, TOKEN_RE, f"unsafe term leaked: {term!r}")
        # 操作符只允许作为我们生成的 OR 分隔符出现，不允许词项内注入。
        for ch in "!():'\"\\;*<>":
            self.assertNotIn(ch, "".join(plan.terms))
        self.assertNotIn(":*", plan.expression)
        self.assertNotIn("<->", plan.expression)
        self.assertNotIn("<N>", plan.expression)

    def test_empty_query_is_invalid_safe_degrade(self):
        for q in ("", "   ", "\t\n"):
            plan = self._build(q)
            self.assertFalse(plan.valid)
            self.assertEqual(plan.reason, "empty")
            self.assertEqual(plan.expression, "")
            self.assertEqual(plan.terms, ())

    def test_no_valid_terms_is_invalid(self):
        plan = self._build("||| &&& !!! () :: **")
        self.assertFalse(plan.valid)
        self.assertEqual(plan.reason, "no_valid_terms")
        self.assertEqual(plan.expression, "")

    def test_overlong_query_bounded(self):
        query = " ".join(f"term{i}" for i in range(500)) + " " + ("x" * 5000)
        plan = self._build(query)
        self.assertTrue(plan.valid)
        self.assertLessEqual(len(plan.terms), 16)
        self.assertTrue(plan.truncated)
        for term in plan.terms:
            self.assertLessEqual(len(term), 64)
        self.assertLess(len(plan.expression), 2000)

    def test_audit_relationship(self):
        plan = self._build("Graph Neural Networks")
        self.assertEqual(plan.raw_query, "Graph Neural Networks")
        self.assertTrue(plan.rule_version)
        # expression 必须能由 terms 唯一复现（可审计关系）
        expected = " | ".join(f"'{t}'" for t in plan.terms)
        self.assertEqual(plan.expression, expected)

    def test_no_wildcard_no_prefix_expansion(self):
        plan = self._build("detect:* graph <-> neural | fraud")
        for term in plan.terms:
            self.assertRegex(term, TOKEN_RE)
        self.assertNotIn(":*", plan.expression)
        self.assertNotIn("<->", plan.expression)

    def test_deterministic(self):
        q = "Alpha beta ALPHA gamma 中文 中文 delta"
        a, b = self._build(q), self._build(q)
        self.assertEqual(a.terms, b.terms)
        self.assertEqual(a.expression, b.expression)


# ---------------------------------------------------------------------------
# 2) Repository / SearchService SQL 构造（mock 编译，不连库）
# ---------------------------------------------------------------------------


class TestRepositorySQL(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()

    def test_default_signature_kwarg_false(self):
        self.assertIs(
            inspect.signature(ChunkSearchRepository.__init__)
            .parameters["fts_or_enabled"].default,
            False,
        )
        self.assertIs(
            inspect.signature(SearchService.__init__)
            .parameters["fts_or_enabled"].default,
            False,
        )

    def test_default_disabled_uses_and_websearch(self):
        sql, params, _ = _compiled(self.db, "graph neural")
        self.assertIn("websearch_to_tsquery(", sql)
        self.assertNotIn(" to_tsquery(", sql)  # 不含独立 to_tsquery(
        self.assertIn("graph neural", params.values())  # 原样绑定

    def test_or_enabled_uses_to_tsquery_with_or_expression(self):
        sql, params, _ = _compiled(
            self.db, "graph neural", fts_or_enabled=True
        )
        self.assertIn("to_tsquery(", sql)
        self.assertNotIn("websearch_to_tsquery(", sql)
        or_expr = "'graph' | 'neural'"
        self.assertIn(or_expr, params.values())
        # 索引左侧表达式不变
        self.assertIn("to_tsvector(:to_tsvector_1, chunks.content)", sql)

    def test_index_left_expression_unchanged(self):
        sql_off, _, _ = _compiled(self.db, "graph neural")
        sql_on, _, _ = _compiled(self.db, "graph neural", fts_or_enabled=True)
        for sql in (sql_off, sql_on):
            self.assertIn(
                "to_tsvector(:to_tsvector_1, chunks.content)", sql
            )
            self.assertIn(" @@ ", sql)

    def test_and_vs_or_only_boolean_relation_changes(self):
        sql_off, p_off, _ = _compiled(self.db, "graph neural networks")
        sql_on, p_on, _ = _compiled(
            self.db, "graph neural networks", fts_or_enabled=True
        )
        # 归一化 tsquery 函数与占位符后，其余 SQL 骨架逐字符相同。
        def normalize(sql):
            sql = sql.replace("websearch_to_tsquery(:websearch_to_tsquery_1, :websearch_to_tsquery_2)",
                              "TSQUERY(:cfg, :query)")
            sql = sql.replace("to_tsquery(:to_tsquery_1, :to_tsquery_2)",
                              "TSQUERY(:cfg, :query)")
            return sql
        self.assertEqual(normalize(sql_off), normalize(sql_on))
        # 只有 tsquery 绑定值不同（AND 原串 vs OR 表达式）
        self.assertIn("graph neural networks", p_off.values())
        self.assertIn("'graph' | 'neural' | 'networks'", p_on.values())

    def test_parameter_binding_not_inlined(self):
        sql, params, _ = _compiled(
            self.db, "graph neural", fts_or_enabled=True
        )
        # OR 表达式是绑定参数值，不是内联进 SQL 的字面量
        self.assertNotIn("'graph' | 'neural'", sql)
        self.assertIn(":to_tsquery_2", sql)
        self.assertIn("'graph' | 'neural'", params.values())

    def test_document_id_filter_and_order_by_unchanged(self):
        sql, params, _ = _compiled(
            self.db, "graph neural", fts_or_enabled=True, document_id=42
        )
        self.assertIn("document_id", sql)
        self.assertEqual(42, list(params.values())[list(params.values()).index(42)])
        self.assertIn("ts_rank(", sql)
        self.assertIn("DESC", sql)
        self.assertIn("chunks.document_id ASC", sql)
        self.assertIn("chunks.chunk_index ASC", sql)
        self.assertIn("chunks.id ASC", sql)

    def test_literal_branch_identical_regardless_of_switch(self):
        off, p_off, _ = _compiled(self.db, "graph neural", mode="literal")
        on, p_on, _ = _compiled(
            self.db, "graph neural", mode="literal", fts_or_enabled=True
        )
        self.assertEqual(off, on)
        self.assertEqual(p_off, p_on)

    def test_invalid_query_degrades_to_and_when_enabled(self):
        sql, params, _ = _compiled(
            self.db, "||| &&& !!! ()", fts_or_enabled=True
        )
        self.assertIn("websearch_to_tsquery(", sql)  # 安全退化
        self.assertNotIn(" to_tsquery(", sql)

    def test_empty_query_raises_valueerror_both_modes(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled), self.assertRaises(ValueError):
                db = MagicMock()
                db.execute.return_value = []
                ChunkSearchRepository(db, fts_or_enabled=enabled).search(
                    "   ", mode="fts", document_id=7, limit=20
                )

    def test_no_hit_query_still_valid_sql(self):
        sql, params, _ = _compiled(
            self.db, "zzzznotexist qqqqnotexist", fts_or_enabled=True
        )
        self.assertIn(" @@ ", sql)  # 绝不放宽成无条件全表
        self.assertIn("to_tsquery(", sql)


# ---------------------------------------------------------------------------
# 3) 默认关闭一致性 / hybrid 一致性 / 只读守卫
# ---------------------------------------------------------------------------


class TestParityAndSafety(unittest.TestCase):
    def test_default_disabled_equals_explicit_false(self):
        db1, db2 = MagicMock(), MagicMock()
        off, p_off, _ = _compiled(db1, "graph neural networks")
        exp_false, p_false, _ = _compiled(
            db2, "graph neural networks", fts_or_enabled=False
        )
        self.assertEqual(off, exp_false)
        self.assertEqual(p_off, p_false)

    def test_search_service_propagates_switch(self):
        db = MagicMock()
        self.assertFalse(SearchService(db).chunks.fts_or_enabled)
        self.assertTrue(
            SearchService(db, fts_or_enabled=True).chunks.fts_or_enabled
        )

    def test_fts_and_hybrid_share_same_or_repository(self):
        from app.evaluation.agent_quality import b0_runner

        db = MagicMock()
        db.execute.return_value = []
        service = SearchService(db, fts_or_enabled=True)

        captured = []

        def search_fn(query, mode, document_id, limit):
            captured.append(mode)
            return service.search_chunks(
                query, mode=mode, document_id=document_id, limit=limit
            )

        query = {
            "query_id": "b2:0:A", "case_id": "b2", "group": "A",
            "query": "graph neural", "document_id": 7,
            "target_chunk_id": 1, "limit": 20,
        }
        b0_runner.run_one(search_fn, query, "hybrid")
        # hybrid 内部走 literal + fts 两路；fts 路由同一个 OR repository 服务
        self.assertIn("fts", captured)
        # 单独 fts 行也用同一开关
        self.assertTrue(service.chunks.fts_or_enabled)

    def test_or_expression_passes_read_only_guard(self):
        # 构造出的语句是 SELECT；词项里的 ; / -- 不进 SQL 字面量（绑定参数）
        db = MagicMock()
        sql, params, _ = _compiled(
            db,
            "graph; DROP TABLE chunks -- neural",
            fts_or_enabled=True,
        )
        self.assertTrue(sql.lstrip().upper().startswith("SELECT"))
        guard_write_statement(sql)  # 连接级守卫放行
        assert_read_only_statement(
            "SELECT id FROM chunks WHERE document_id = :did"
        )
        # 恶意片段只作为绑定参数值存在，不构成多语句 SQL
        self.assertNotIn("DROP TABLE", sql)

    def test_retrieval_source_unchanged(self):
        # 开关不改变返回对象的 retrieval_source / 字段集合（不改 API 结构）
        from app.services.chunk_search_repository import ChunkSearchHit
        fields = {f for f in ChunkSearchHit.__dataclass_fields__}
        self.assertEqual(
            fields,
            {"document_id", "chunk_id", "page_start", "page_end",
             "content", "score", "retrieval_source"},
        )


if __name__ == "__main__":
    unittest.main()
