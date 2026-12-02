"""P1-1 整改二：Evidence Collector 确定性择优的先行失败测试。

纯逻辑、不连库、不调模型。可在隔离 venv 用 ``--noconftest`` 跑。

对应任务书第八节 Collector 清单：
正常收集 / 重复 Chunk / 满池后替换 / 满池后拒绝低价值候选 /
单篇多 Chunk / 多篇文档 / 同页不同 Chunk / score 缺失 /
不可比 score / 候选顺序变化 / 决策确定性 / 引用归属一致 /
空候选和异常输入 / 公共 Schema 不变 / max_evidence 边界 /
去掉池满早退 / 旧行为可逐字回退。

**先行失败取证**：本文件不 import 任何新模块，直接对旧 ``collect_evidence``
断言整改后的预期行为；旧实现下应出现真实的 AssertionError（缺陷证据），
而不是依赖「模块不存在」的 import 错误。
"""
from __future__ import annotations

import unittest

from app.agent.evidence import AgentEvidence, collect_evidence
from app.agent.tool_executor import ToolExecutionResult


def cand(
    chunk_id: int,
    *,
    doc: int = 31,
    page: int = 3,
    score: float | None = None,
    source: str | None = None,
    content: str | None = None,
    title: str | None = None,
) -> dict:
    """构造一条合法且可被 AgentEvidence 校验的候选 dict。"""

    item = {
        "document_id": doc,
        "chunk_id": chunk_id,
        "title": title or "Paper",
        "page_start": page,
        "page_end": page,
        "content": content or f"body {doc}-{chunk_id}",
    }
    if score is not None:
        item["score"] = score
    if source is not None:
        item["retrieval_source"] = source
    return item


def result(
    candidates,
    *,
    name: str = "search_chunks",
    status: str = "success",
    call_id: str = "c1",
) -> ToolExecutionResult:
    return ToolExecutionResult(
        call_id=call_id,
        name=name,
        status=status,
        output=candidates,
        elapsed_ms=1.0,
    )


def keys(evidence) -> list[tuple[int, int]]:
    return [(e.document_id, e.chunk_id) for e in evidence]


class TestCollectorBaselineContract(unittest.TestCase):
    """旧实现已正确、整改后必须保持不变的护栏。"""

    def test_normal_collection(self):
        ev = collect_evidence([result([cand(101), cand(102), cand(103)])])
        self.assertEqual(len(ev), 3)
        self.assertTrue(all(isinstance(e, AgentEvidence) for e in ev))

    def test_duplicate_chunk_deduped(self):
        ev = collect_evidence([result([cand(101), cand(101), cand(101)])])
        self.assertEqual(keys(ev), [(31, 101)])

    def test_single_document_multiple_chunks(self):
        ev = collect_evidence(
            [result([cand(i, page=i) for i in range(1, 7)])]
        )
        self.assertEqual(len(ev), 6)
        self.assertEqual({e.document_id for e in ev}, {31})

    def test_same_page_different_chunks_distinct(self):
        ev = collect_evidence(
            [result([cand(101, page=3), cand(102, page=3), cand(103, page=3)])]
        )
        self.assertEqual(len(ev), 3)

    def test_score_missing_tolerated(self):
        ev = collect_evidence([result([cand(101), cand(102)])])
        self.assertEqual(len(ev), 2)

    def test_decision_is_deterministic(self):
        payload = [result([cand(101), cand(102), cand(103)])]
        self.assertEqual(keys(collect_evidence(payload)), keys(collect_evidence(payload)))

    def test_citation_attribution_consistent(self):
        items = [
            cand(101, doc=31, page=3, content="alpha"),
            cand(102, doc=31, page=5, content="beta"),
            cand(201, doc=58, page=9, content="gamma"),
        ]
        ev = collect_evidence([result(items)])
        truth = {
            (i["document_id"], i["chunk_id"]): i for i in items
        }
        for e in ev:
            src = truth[(e.document_id, e.chunk_id)]
            self.assertEqual(e.page_start, src["page_start"])
            self.assertEqual(e.content, src["content"])

    def test_empty_and_abnormal_inputs(self):
        bad = [
            None,
            42,
            "not a dict",
            {"document_id": 31},             # 缺字段
            cand(101, page=0),               # page_start < 1
            {**cand(101), "page_end": 1},   # page_end < page_start
            {**cand(101), "chunk_id": -5},  # chunk_id <= 0
        ]
        self.assertEqual(
            collect_evidence([result(bad, status="execution_error")]), []
        )
        self.assertEqual(
            collect_evidence([result(bad, name="unknown_tool")]), []
        )
        self.assertEqual(collect_evidence([result([])]), [])
        self.assertEqual(collect_evidence([]), [])
        self.assertEqual(collect_evidence([result(bad)]), [])
        # 混入一条合法候选时，异常项不得污染结果。
        self.assertEqual(
            keys(collect_evidence([result(bad + [cand(101)])])),
            [(31, 101)],
        )

    def test_public_schema_unchanged(self):
        self.assertEqual(
            set(AgentEvidence.model_fields),
            {
                "document_id", "chunk_id", "title",
                "page_start", "page_end", "content",
            },
        )
        self.assertEqual(AgentEvidence.model_config.get("extra"), "forbid")

    def test_max_evidence_boundary(self):
        payload = [result([cand(i) for i in range(1, 16)])]
        for limit in (1, 2, 10):
            self.assertEqual(len(collect_evidence(payload, max_evidence=limit)), limit)
        with self.assertRaises(ValueError):
            collect_evidence(payload, max_evidence=0)


class TestCollectorRankingFailures(unittest.TestCase):
    """整改目标：这些断言在旧「先到先得 + 池满立即 return」实现下应失败。"""

    def test_pool_full_later_result_target_enters(self):
        """D1/D5：前 10 条低价值首页证据不得把后续 result 的目标 chunk 挡在池外。"""
        first = [cand(9000 + i, doc=31, page=1) for i in range(10)]
        target = cand(4739, doc=58, page=9)
        ev = collect_evidence(
            [result(first), result([target], call_id="c2")]
        )
        self.assertIn(
            (58, 4739), keys(ev),
            "池满后后续 result 的目标证据被无条件忽略（缺陷 Q4/Q7）",
        )
        self.assertEqual(len(ev), 10)

    def test_pool_full_rejects_low_value_same_page_chunk(self):
        """同页大量 chunk 不应挤占全部名额；跨文档目标必须入选。"""
        noisy = [cand(9000 + i, doc=31, page=1) for i in range(20)]
        target = cand(4739, doc=58, page=9)
        ev = collect_evidence([result(noisy), result([target], call_id="c2")])
        self.assertIn((58, 4739), keys(ev))
        same_page = sum(1 for e in ev if e.document_id == 31 and e.page_start == 1)
        self.assertLess(
            same_page, 10,
            "同一页面低价值 chunk 挤占了全部名额（缺陷 Q6）",
        )

    def test_multi_document_coverage(self):
        """跨文档问题：前 10 条不得全部来自同一篇文档。"""
        ev = collect_evidence(
            [
                result([cand(i, doc=31) for i in range(1, 8)]),
                result([cand(i, doc=58) for i in range(100, 107)], call_id="c2"),
                result([cand(i, doc=77) for i in range(200, 205)], call_id="c3"),
            ]
        )
        self.assertEqual(
            {e.document_id for e in ev}, {31, 58, 77},
            "证据池被第一篇文档垄断，跨文档覆盖缺失（缺陷 Q5/Q8）",
        )

    def test_no_early_return_all_results_participate(self):
        """15 个候选分布在 3 个 result，最后一个 result 的目标应参与择优。"""
        ev = collect_evidence(
            [
                result([cand(9000 + i, doc=31, page=1) for i in range(6)]),
                result([cand(9100 + i, doc=31, page=2) for i in range(6)], call_id="c2"),
                result([cand(4739, doc=58, page=9)], call_id="c3"),
            ]
        )
        self.assertIn((58, 4739), keys(ev))

    def test_candidate_order_permutation_is_deterministic(self):
        """排序键不得依赖到达顺序；打乱候选顺序后输出应完全一致。"""
        items = [
            cand(101, doc=31, page=1),
            cand(102, doc=31, page=1),
            cand(201, doc=58, page=9),
            cand(202, doc=58, page=9),
            cand(301, doc=77, page=2),
        ]
        forward = keys(collect_evidence([result(list(items))], max_evidence=3))
        backward = keys(collect_evidence([result(list(reversed(items)))], max_evidence=3))
        self.assertEqual(
            forward, backward,
            "先到先得导致候选顺序变化时证据选择随之改变（非确定性排序）",
        )

    def test_incomparable_scores_do_not_change_selection(self):
        """不同模式 score 量纲不可比，不得参与跨模式排序。"""
        items = [
            cand(101, doc=31, page=1, score=1.0, source="postgres_literal"),
            cand(201, doc=58, page=9, score=0.0007, source="postgres_fts"),
            cand(301, doc=77, page=2, score=0.0164, source="rrf"),
        ]
        with_scores = keys(collect_evidence([result(items)], max_evidence=2))
        stripped = [
            {k: v for k, v in i.items() if k not in ("score", "retrieval_source")}
            for i in items
        ]
        without_scores = keys(collect_evidence([result(stripped)], max_evidence=2))
        self.assertEqual(with_scores, without_scores)

        inverted = [
            {**i, "score": 999.0} if i["chunk_id"] == 201 else i
            for i in items
        ]
        self.assertEqual(
            keys(collect_evidence([result(inverted)], max_evidence=2)),
            with_scores,
            "score 参与了排序（literal=1.0 / fts=ts_rank / hybrid=RRF 不可比）",
        )


class TestRankedToggle(unittest.TestCase):
    """``ranked=False`` 必须逐字回退旧行为，用于 A/B 与回归护栏。"""

    def test_ranked_off_matches_first_come_first_served(self):
        first = [cand(9000 + i, doc=31, page=1) for i in range(3)]
        payload = [result(first), result([cand(4739, doc=58)], call_id="c2")]
        try:
            legacy = collect_evidence(payload, max_evidence=2, ranked=False)
        except TypeError as exc:
            self.fail(f"ranked 开关尚未实现（契约缺失）：{exc}")
        self.assertEqual(keys(legacy), [(31, 9000), (31, 9001)])


if __name__ == "__main__":
    unittest.main()
