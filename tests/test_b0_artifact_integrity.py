"""Step 1（B-2 前置修复）：B-0 评估工具产物正确性的先行失败测试。

用 stdlib unittest 编写，隔离运行、不连数据库、不写真实 results 目录：

    .venv/bin/python -m unittest tests.test_b0_artifact_integrity -v

覆盖任务书 Step 1 的 5 条要求：

1. 某组所有 mode 都 measured 时，组级 ``status`` 不得保留
   ``awaiting_benchmark_data``（缺陷①）。
2. ``--from-rows`` 离线重算不得覆盖原始实跑 ``manifest``（缺陷②）。
3. 离线重算使用独立 run-id / 独立输出路径（缺陷③）。
4. 原始 rows / manifest / M6-B 冻结快照字节不变（缺陷④护栏）。
5. 历史报告的读取兼容性：修复只动组级 status，不改任何 Recall 数字，
   旧结构仍可被 ``render_markdown`` 读取（缺陷⑤）。

这些测试在修复前**必须失败**（测试先行）；修复后全绿。
"""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.evaluation.agent_quality.b0_report import build_report, render_markdown
from scripts import run_b0_retrieval_benchmark as runner

ROOT = Path(__file__).resolve().parents[1]
QUERY_SET = ROOT / "evaluation/questions/b0/agent_quality_b0_queries.json"
HISTORY_ROWS = ROOT / "evaluation/results/agent_quality_b0_20261124-wsl1.rows.json"
HISTORY_REPORT = ROOT / "evaluation/results/agent_quality_b0_20261124-wsl1.report.json"
SNAPSHOT = ROOT / "evaluation/results/agent_quality_aq-20261123-192908.json"
SNAPSHOT_PREFIX = "00ed2cdb"  # M6-B 冻结字节口径


def _sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _query_set() -> dict:
    return json.loads(QUERY_SET.read_text(encoding="utf-8"))


def _rows() -> list[dict]:
    return json.loads(HISTORY_ROWS.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 缺陷①：组级 status
# ---------------------------------------------------------------------------


class TestStep1_GroupStatus(unittest.TestCase):
    """全 measured 时组级 status 必须推进；部分/无数据时保持保守。"""

    def setUp(self):
        self.qs = _query_set()
        self.rows = _rows()

    def test_all_modes_measured_marks_group_measured(self):
        rep = build_report(self.rows, self.qs)
        for group in ("A", "B", "C"):
            for mode in ("literal", "fts", "hybrid"):
                self.assertEqual(
                    rep["groups"][group]["modes"][mode]["status"], "measured"
                )
            self.assertEqual(
                rep["groups"][group]["status"], "measured",
                f"group {group}: all 3 modes measured, but group-level status "
                f"is still {rep['groups'][group]['status']!r}",
            )

    def test_partial_rows_keep_unmeasured_groups_awaiting(self):
        """只有 A 组有数据时，A 应为 measured，B/C 仍为 awaiting（不误标）。"""
        a_rows = [r for r in self.rows if r["group"] == "A"]
        rep = build_report(a_rows, self.qs)
        self.assertEqual(rep["groups"]["A"]["status"], "measured")
        self.assertEqual(rep["groups"]["B"]["status"], "awaiting_benchmark_data")
        self.assertEqual(rep["groups"]["C"]["status"], "awaiting_benchmark_data")

    def test_empty_rows_skeleton_all_awaiting(self):
        rep = build_report([], self.qs)
        self.assertEqual(rep["status"], "awaiting_benchmark_data")
        for group in ("A", "B", "C"):
            self.assertEqual(
                rep["groups"][group]["status"], "awaiting_benchmark_data"
            )


# ---------------------------------------------------------------------------
# 缺陷⑤：历史报告读取兼容性（数字不变 + 旧结构可读）
# ---------------------------------------------------------------------------


class TestStep1_HistoryCompatibility(unittest.TestCase):
    """修复只动 status，不改任何实测数字；旧 report.json 仍可渲染。"""

    def setUp(self):
        self.qs = _query_set()
        self.rows = _rows()
        self.history = json.loads(HISTORY_REPORT.read_text(encoding="utf-8"))
        self.new = build_report(self.rows, self.qs)

    def _assert_equal_or_close(self, hist, new, ctx: str):
        """浮点用容差比较，其余用精确比较。

        Python 3.12+ 对内置 ``sum()`` 的浮点序列启用补偿求和，与 3.11
        朴素左折叠在末位（~1e-17）可能不同。历史 report.json 由 WSL
        3.11 生成，本测试可能在 3.13 托管 venv 里复算——同一份 rows、
        同一段代码，仅跨版本序列化尾数差异，不是指标变化。用 12 位小数
        等价即可证明「数字未变」，同时不误伤这个可复现的跨版本事实。
        """
        if hist is None or new is None:
            self.assertEqual(hist, new, ctx)
        elif isinstance(hist, float) and isinstance(new, float):
            self.assertAlmostEqual(hist, new, places=12, msg=ctx)
        else:
            self.assertEqual(hist, new, ctx)

    def _assert_mode_numbers_equal(self, hist: dict, new: dict, ctx: str):
        for key in (
            "n_queries", "sql_queries", "tool_calls", "errors",
            "latency_p50_ms", "latency_p95_ms", "candidate_hit_rate",
            "irrelevant_result_ratio", "target_rank_median",
            "target_rank_found", "target_rank_missing", "all_anchor_hit_rate",
        ):
            self._assert_equal_or_close(hist.get(key), new.get(key), f"{ctx}.{key}")
        for k in ("5", "10", "20"):
            self._assert_equal_or_close(
                hist["recall_at"].get(k), new["recall_at"].get(k),
                f"{ctx}.recall_at[{k}]",
            )
        self.assertEqual(
            hist.get("failure_layers"), new.get("failure_layers"),
            f"{ctx}.failure_layers",
        )

    def test_all_numeric_fields_identical_to_history(self):
        for group in ("A", "B", "C"):
            for mode in ("literal", "fts", "hybrid"):
                self._assert_mode_numbers_equal(
                    self.history["groups"][group]["modes"][mode],
                    self.new["groups"][group]["modes"][mode],
                    f"{group}/{mode}",
                )

    def test_history_report_still_renders(self):
        md = render_markdown(self.history)
        self.assertIn("Recall@5", md)
        self.assertIn("measured", md)

    def test_top_level_and_group_status_after_fix(self):
        self.assertEqual(self.new["status"], "measured")
        for group in ("A", "B", "C"):
            self.assertEqual(self.new["groups"][group]["status"], "measured")


# ---------------------------------------------------------------------------
# 缺陷②③④：--from-rows 不覆盖实跑产物，独立路径，字节不变
# ---------------------------------------------------------------------------


class TestStep1_FromRowsIntegrity(unittest.TestCase):
    """重定向 runner.RESULTS 到临时目录，模拟已存在的实跑产物。"""

    def setUp(self):
        self.qs = _query_set()
        self.rows = _rows()[:9]  # 少量行即可，只关心产物不被覆盖
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmpdir = Path(tmp.name)
        patcher = mock.patch.object(runner, "RESULTS", self.tmpdir)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.run_id = "step1-fixture"
        self.stem = f"agent_quality_b0_{self.run_id}"

        # 预置「实跑」manifest 与 rows，模拟用户 WSL 实跑后已存在的产物。
        self.real_manifest = self.tmpdir / f"{self.stem}.manifest.json"
        self.real_manifest.write_text(
            json.dumps(
                {
                    "kind": "b0_retrieval_benchmark_manifest",
                    "run_id": self.run_id,
                    "from_rows_recompute": False,
                    "database": "docurag_dev",
                    "read_only_enforced": True,
                    "sql_guard_enforced": True,
                    "n_rows": 1062,
                    "report_status": "measured",
                },
                ensure_ascii=False, indent=2,
            ),
            encoding="utf-8",
        )
        self.real_rows = self.tmpdir / f"{self.stem}.rows.json"
        self.real_rows.write_text(
            json.dumps(_rows(), ensure_ascii=False), encoding="utf-8"
        )
        self.manifest_before = _sha(self.real_manifest)
        self.rows_before = _sha(self.real_rows)

    def _call_from_rows(self):
        return runner.write_outputs(
            self.run_id, self.rows, self.qs,
            snapshot_sha="00ed2cdbac5a3314", database="n/a (recompute)",
            read_only=False, sql_guard=False, from_rows=True,
        )

    def test_from_rows_does_not_overwrite_real_manifest(self):
        self._call_from_rows()
        self.assertEqual(
            _sha(self.real_manifest), self.manifest_before,
            "--from-rows overwrote the real-run manifest (audit record lost)",
        )
        m = json.loads(self.real_manifest.read_text(encoding="utf-8"))
        self.assertFalse(m["from_rows_recompute"])
        self.assertTrue(m["read_only_enforced"])

    def test_from_rows_preserves_real_rows(self):
        self._call_from_rows()
        self.assertEqual(_sha(self.real_rows), self.rows_before)

    def test_recompute_sidecar_is_separate_and_flagged(self):
        self._call_from_rows()
        sidecar = self.tmpdir / f"{self.stem}.recompute.json"
        self.assertTrue(
            sidecar.exists(),
            "expected a separate recompute sidecar, not a manifest overwrite",
        )
        d = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertTrue(d.get("from_rows_recompute") is True)

    def test_recompute_run_id_derives_new_stem(self):
        fn = getattr(runner, "recompute_run_id", None)
        self.assertIsNotNone(fn, "runner.recompute_run_id is missing")
        derived = fn(self.run_id)
        self.assertNotEqual(derived, self.run_id)
        self.assertTrue(derived.endswith("recompute"))
        self.assertEqual(derived, fn(self.run_id))  # 确定性


# ---------------------------------------------------------------------------
# 缺陷④护栏：冻结输入与真实实跑产物字节不变
# ---------------------------------------------------------------------------


class TestStep1_FrozenInputsUntouched(unittest.TestCase):
    def test_m6b_snapshot_bytes_prefix_unchanged(self):
        self.assertTrue(_sha(SNAPSHOT).startswith(SNAPSHOT_PREFIX))

    def test_from_rows_cli_uses_independent_stem(self):
        """跑 main() 的 --from-rows 分支（写重定向到 tmp），
        实跑 stem 的 manifest 不应被创建/覆盖，报告应落在独立 -recompute stem。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tmpdir = Path(tmp.name)
        patcher = mock.patch.object(runner, "RESULTS", tmpdir)
        patcher.start()
        self.addCleanup(patcher.stop)

        argv_before = sys.argv
        sys.argv = [
            "run_b0_retrieval_benchmark",
            "--from-rows", str(HISTORY_ROWS),
            "--run-id", "20261124-wsl1",
        ]
        try:
            rc = runner.main()
        finally:
            sys.argv = argv_before

        self.assertEqual(rc, 0)
        self.assertFalse(
            (tmpdir / "agent_quality_b0_20261124-wsl1.manifest.json").exists(),
            "--from-rows must NOT write the real-run manifest",
        )
        self.assertTrue(
            (tmpdir / "agent_quality_b0_20261124-wsl1-recompute.report.json").exists(),
            "--from-rows should emit report under an independent '-recompute' stem",
        )


if __name__ == "__main__":
    unittest.main()
