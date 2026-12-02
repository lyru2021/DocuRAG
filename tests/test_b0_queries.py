"""P1-1 / B-0：固定查询集生成规则的纯逻辑单测（不连数据库）。

三组查询必须独立、生成规则确定、可复现、与冻结题集/快照绑定。
"""
from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path

from app.evaluation.agent_quality import b0_queries as b0

ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "evaluation/questions/v2/agent_quality_v2.json"
SNAPSHOT = ROOT / "evaluation/results/agent_quality_aq-20261123-192908.json"


def _fixture():
    dataset = json.loads(DATASET.read_text(encoding="utf-8"))
    snap = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    return dataset, snap


class TestQuerySetShape(unittest.TestCase):
    def setUp(self):
        self.dataset, self.snap = _fixture()
        self.qs = b0.build_query_set(self.dataset, self.snap)

    def test_version_and_binding(self):
        self.assertEqual(self.qs["version"], b0.QUERY_SET_VERSION)
        self.assertEqual(self.qs["dataset_sha256"],
                         "080d38b499b2408d6a498140d8643fe9947cae7c9cb02d60996dac8a8be8c04b")
        self.assertEqual(self.qs["evaluation_run_id"], "aq-20261123-192908")
        self.assertEqual(self.qs["n_anchors"], 118)
        self.assertEqual(self.qs["n_cases_with_anchors"], 63)

    def test_three_groups_independent_and_complete(self):
        from collections import Counter
        groups = Counter(q["group"] for q in self.qs["queries"])
        self.assertEqual(dict(groups), {"A": 118, "B": 118, "C": 118})
        self.assertEqual(len(self.qs["queries"]), 354)
        # 每个 query_id 唯一
        ids = [q["query_id"] for q in self.qs["queries"]]
        self.assertEqual(len(ids), len(set(ids)))

    def test_each_query_binds_anchor_chunk_and_document(self):
        snap_by_id = {c["question_id"]: c for c in self.snap["cases"]}
        for q in self.qs["queries"]:
            expected = snap_by_id[q["case_id"]]["expected_chunk_ids"][q["anchor_index"]]
            self.assertEqual(q["target_chunk_id"], expected)
            self.assertIn(q["document_id"], q["target_document_ids"])
            self.assertGreater(q["limit"], 0)
            self.assertTrue(q["query"].strip())
            self.assertLessEqual(len(q["query"]), 300)  # 工具层 query 上限

    def test_deterministic_and_sha_stable(self):
        again = b0.build_query_set(self.dataset, self.snap)
        self.assertEqual(self.qs["queries"], again["queries"])
        self.assertEqual(self.qs["query_set_sha256"], again["query_set_sha256"])
        self.assertEqual(len(self.qs["query_set_sha256"]), 64)

    def test_generation_rules_are_declared(self):
        rules = self.qs["generation_rules"]
        for key in ("A_anchor_verbatim", "B_content_keywords", "C_question_fields",
                    "keyword_tokenizer", "stopwords", "max_keywords", "top_k_values",
                    "modes", "document_scope"):
            self.assertIn(key, rules)
        self.assertEqual(rules["top_k_values"], [5, 10, 20])
        self.assertEqual(rules["modes"], ["literal", "fts", "hybrid"])


class TestQueryGroups(unittest.TestCase):
    def setUp(self):
        self.dataset, self.snap = _fixture()
        self.qs = b0.build_query_set(self.dataset, self.snap)
        self.by_group = {g: [q for q in self.qs["queries"] if q["group"] == g]
                         for g in "ABC"}

    def test_A_is_anchor_verbatim(self):
        # A 组逐字等于锚点原文（去首尾空白），不得做归一化/分词
        anchors = {}
        for case in self.dataset["cases"]:
            for i, ev in enumerate(case["expected_evidence"]):
                anchors[(case["question_id"], i)] = ev["anchor"]
        for q in self.by_group["A"]:
            self.assertEqual(q["query"], anchors[(q["case_id"], q["anchor_index"])].strip())

    def test_B_is_content_keywords_not_verbatim(self):
        for q in self.by_group["B"]:
            self.assertNotIn("\n", q["query"])
            self.assertLessEqual(len(q["query"].split()), b0.MAX_KEYWORDS)
            # 关键词不应含标点噪声
            self.assertFalse(any(ch in q["query"] for ch in "(),;:\""))

    def test_C_is_question_field_words(self):
        for q in self.by_group["C"]:
            self.assertTrue(q["query"].strip())
            self.assertLessEqual(len(q["query"]), 300)

    def test_groups_not_mixed_in_reporting(self):
        # 报告层必须能按组独立聚合，不得把 A 组结果当真实用户查询
        report = b0.empty_report(self.qs)
        self.assertEqual(set(report["groups"].keys()), {"A", "B", "C"})
        self.assertTrue(report["group_isolation"])
        self.assertTrue(report["A_is_upper_bound_not_user_recall"])
        self.assertEqual(report["evaluation_kind"], "Retrieval Offline Evaluation")
        self.assertFalse(report["agent_quality_claim"])

    def test_no_paid_or_agent_fields(self):
        blob = json.dumps(self.qs, ensure_ascii=False)
        for forbidden in ("api_key", "reasoning", "pdf_body", "answer"):
            # 'answer' 可能出现在题面字段词里，只校验敏感键名而非自然语言
            if forbidden in ("api_key", "reasoning", "pdf_body"):
                self.assertNotIn(f'"{forbidden}"', blob)


class TestRecallAndDiagnosis(unittest.TestCase):
    """Recall@k / 候选失败 / 排序失败 / 证据池截断的纯函数判定。"""

    def test_recall_at_k(self):
        ranked = [10, 20, 30, 40, 50]
        self.assertEqual(b0.recall_at_k(ranked, 30, 5), 1)
        self.assertEqual(b0.recall_at_k(ranked, 30, 2), 0)
        self.assertEqual(b0.recall_at_k(ranked, 999, 5), 0)
        self.assertEqual(b0.recall_at_k([], 30, 5), 0)

    def test_candidate_vs_ranking_failure(self):
        # 目标 chunk 在候选池(20)但排序后 >k → ranking 失败
        self.assertEqual(b0.classify_failure(
            target=7, candidate_chunk_ids=[1, 2, 7], ranked_chunk_ids=[1, 2, 3], k=2,
            pool_full=False), "ranking")
        # 目标不在候选池 → candidate 失败
        self.assertEqual(b0.classify_failure(
            target=7, candidate_chunk_ids=[1, 2, 3], ranked_chunk_ids=[1, 2, 3], k=2,
            pool_full=False), "candidate")
        # 命中
        self.assertEqual(b0.classify_failure(
            target=1, candidate_chunk_ids=[1, 2, 3], ranked_chunk_ids=[1, 2, 3], k=2,
            pool_full=False), "hit")
        # 证据池满且未命中 → 单独标记（Agent 层截断，非 SQL 失败）
        self.assertEqual(b0.classify_failure(
            target=7, candidate_chunk_ids=[1, 2, 7], ranked_chunk_ids=[1, 2, 3], k=2,
            pool_full=True), "evidence_pool_truncated")

    def test_p95_nearest_rank(self):
        # 复用 M2 口径：nearest-rank，不插值
        from app.evaluation.agent_quality.metrics import percentile
        self.assertEqual(percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 30], 95), 30)


if __name__ == "__main__":
    unittest.main()
