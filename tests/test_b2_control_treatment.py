"""B-2：离线对照准备（runner 开关 / 语料指纹 / Control-Treatment 比较）测试先行。

纯离线，不连数据库、不写真实 results 目录。对应任务书：

* Step 三「对照实验设计」：固定数据集 / 查询集 / 语料指纹核对；
* Step 四「实验前冻结护栏」：护栏常量先定后跑；
* 诚实边界：Control（2026-11-24 冻结 1062 行）的 manifest **没有语料指纹**
  字段（且已被 --from-rows 覆盖过），因此「严格同语料对照」无法由历史产物
  机器证明；比较脚本必须判 ``unverified``，不得假装 ``match``，也不得在无
  Treatment 数据时编造任何 Recall 数字。

先行阶段：``collect_corpus_fingerprint`` / ``b0_compare_control_treatment``
尚未实现，测试应 FAIL/ERROR（取证后再实现）。
"""
from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path
from unittest import mock

from scripts import run_b0_retrieval_benchmark as runner

ROOT = Path(__file__).resolve().parents[1]
CONTROL_ROWS = ROOT / "evaluation/results/agent_quality_b0_20261124-wsl1.rows.json"
CONTROL_MANIFEST = ROOT / "evaluation/results/agent_quality_b0_20261124-wsl1.manifest.json"
SNAPSHOT = ROOT / "evaluation/results/agent_quality_aq-20261123-192908.json"


class TestFtsOrSwitch(unittest.TestCase):
    def test_run_against_database_has_default_off_switch(self):
        import inspect
        sig = inspect.signature(runner.run_against_database)
        self.assertIn("fts_or_enabled", sig.parameters)
        self.assertIs(sig.parameters["fts_or_enabled"].default, False)

    def test_search_service_receives_switch(self):
        """默认关闭：SearchService 收到的 fts_or_enabled 必须是 False；
        显式开启：必须是 True。用 mock 拦截，不连库。"""
        from app.services import search_service as ss

        seen = []
        original = ss.SearchService.__init__

        def spy(self, db, *args, **kwargs):
            seen.append(kwargs.get("fts_or_enabled", False))

        with mock.patch.object(ss.SearchService, "__init__", spy), \
             mock.patch.object(runner, "confirm_read_only", return_value=True), \
             mock.patch("app.evaluation.agent_quality.b0_runner.run_query_set", return_value=[]):
            class FakeSession:
                def __init__(self, engine): pass
                def __enter__(self): return object()
                def __exit__(self, *a): return False
            with mock.patch("sqlalchemy.orm.Session", FakeSession):
                runner.run_against_database(
                    object(), {}, groups=("A",), modes=("literal",),
                    max_queries=1,
                )
                runner.run_against_database(
                    object(), {}, groups=("A",), modes=("literal",),
                    max_queries=1, fts_or_enabled=True,
                )
        self.assertEqual(seen, [False, True])


class TestCorpusFingerprint(unittest.TestCase):
    def _collect(self):
        db = mock.MagicMock()
        row = {"parsed_documents": 106, "total_chunks": 18219, "content_md5": "abc"}
        db.execute.return_value.mappings.return_value.one.return_value = row
        fp = runner.collect_corpus_fingerprint(db)
        return db, fp

    def test_fingerprint_is_read_only_select(self):
        from app.evaluation.agent_quality.b0_report import (
            assert_read_only_statement, guard_write_statement,
        )
        db, _ = self._collect()
        sql = str(db.execute.call_args[0][0])
        self.assertTrue(sql.lstrip().upper().startswith("SELECT"))
        guard_write_statement(sql)
        # 单条 SELECT 也被严格守卫放行
        assert_read_only_statement(sql)

    def test_fingerprint_structure(self):
        _, fp = self._collect()
        self.assertEqual(set(fp.keys()),
                         {"parsed_documents", "total_chunks", "content_md5"})
        self.assertEqual(fp["parsed_documents"], 106)

    def test_control_manifest_has_no_fingerprint(self):
        """诚实边界：冻结的 Control manifest 没有语料指纹字段。"""
        m = json.loads(CONTROL_MANIFEST.read_text(encoding="utf-8"))
        self.assertNotIn("corpus_fingerprint", m)
        self.assertNotIn("corpus_fingerprint", m.get("experiment", {}))


class TestCompareScript(unittest.TestCase):
    def _cmp(self):
        from scripts import b0_compare_control_treatment as cmp
        return cmp

    def test_guardrails_are_frozen_constants(self):
        cmp = self._cmp()
        g = cmp.GUARDRAILS
        self.assertAlmostEqual(g["B_fts_recall_at_5_min"], 0.9153, places=4)
        self.assertAlmostEqual(g["irrelevant_ratio_max_increase"], 0.10, places=4)
        self.assertAlmostEqual(g["p95_latency_max_ratio"], 2.0, places=4)
        self.assertAlmostEqual(g["A_literal_recall_at_5"], 1.0, places=4)
        self.assertAlmostEqual(g["A_hybrid_recall_at_5"], 1.0, places=4)

    def test_no_treatment_data_is_awaiting_not_fabricated(self):
        cmp = self._cmp()
        result = cmp.compare(
            control_report=self._control_report(),
            treatment_report=None,
            control_manifest=self._control_manifest(),
            treatment_manifest=None,
        )
        self.assertEqual(result["status"], "awaiting_treatment_data")
        self.assertFalse(result["agent_quality_claim"])
        # 不得出现任何编造的 Treatment 数字
        self.assertNotIn("metrics_table", result)

    def test_corpus_unverified_when_control_lacks_fingerprint(self):
        """Control 无语料指纹 → 判 unverified，绝不判 match。"""
        cmp = self._cmp()
        verdict = cmp.corpus_verdict(
            control_manifest=self._control_manifest(),
            treatment_manifest={"experiment": {
                "corpus_fingerprint": {"parsed_documents": 106,
                                       "total_chunks": 18219,
                                       "content_md5": "abc"},
            }},
        )
        self.assertEqual(verdict["status"], "unverified")
        self.assertIn("control", verdict["reason"].lower())

    def test_compare_never_claims_quality_improvement(self):
        cmp = self._cmp()
        result = cmp.compare(
            control_report=self._control_report(),
            treatment_report=self._control_report(),  # 用同一份数据跑通 measured 分支
            control_manifest=self._control_manifest(),
            treatment_manifest=self._control_manifest(),
        )
        self.assertFalse(result["agent_quality_claim"])
        self.assertIn("metrics_table", result)
        self.assertIn("guardrails", result)
        # C 组实际 R@5/10/20 必须被报告
        c_keys = [k for k in result["metrics_table"] if k.startswith("C/")]
        self.assertEqual(len(c_keys), 3)

    def _control_report(self):
        from app.evaluation.agent_quality.b0_report import build_report
        qs = json.loads(
            (ROOT / "evaluation/questions/b0/agent_quality_b0_queries.json")
            .read_text(encoding="utf-8")
        )
        rows = json.loads(CONTROL_ROWS.read_text(encoding="utf-8"))
        return build_report(rows, qs)

    def _control_manifest(self):
        return json.loads(CONTROL_MANIFEST.read_text(encoding="utf-8"))


class TestControlDataUntouched(unittest.TestCase):
    def test_control_rows_still_1062(self):
        rows = json.loads(CONTROL_ROWS.read_text(encoding="utf-8"))
        self.assertEqual(len(rows), 1062)

    def test_m6b_snapshot_prefix(self):
        h = hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest()
        self.assertTrue(h.startswith("00ed2cdb"))


if __name__ == "__main__":
    unittest.main()
