"""B-2：Control / Treatment 离线对照比较（纯读文件，不连库、不调模型）。

在 WSL 项目根目录执行（Treatment 实跑完成后，由用户运行）：

    .venv/bin/python -m scripts.b0_compare_control_treatment \
        --control-rows evaluation/results/agent_quality_b0_20261124-wsl1.rows.json \
        --treatment-rows evaluation/results/agent_quality_b0_<treatment>.rows.json \
        --control-manifest evaluation/results/agent_quality_b0_20261124-wsl1.manifest.json \
        --treatment-manifest evaluation/results/agent_quality_b0_<treatment>.manifest.json

职责边界（对应 B-2 任务书）：

* **护栏先冻结后判定**：``GUARDRAILS`` 是实验前写死的常量，不随结果调整。
* **绝不因候选增多就宣称质量提高**：``agent_quality_claim`` 恒为 False；
  C 组必须报告实际 R@5/10/20，不因「空结果率下降」单独判成功。
* **严格同语料对照的诚实边界**：Control（2026-11-24 冻结 1062 行）的
  manifest 未记录语料指纹，且已被 --from-rows 覆盖过，因此 Control/Treatment
  无法用历史产物机器证明同语料；``corpus_verdict`` 判 ``unverified``，
  绝不假装 ``match``。只有双方 manifest 都带相同 fingerprint 才判 match。
* **无 Treatment 数据时不编造数字**：``status=awaiting_treatment_data``，
  不产出 metrics_table，任何 Recall 都留空。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

# 实验前冻结的护栏（Step 四）。这些值不随 Treatment 结果变化。
GUARDRAILS: dict[str, float] = {
    "B_fts_recall_at_5_min": 0.9153,          # B/fts Recall@5 不低于
    "irrelevant_ratio_max_increase": 0.10,     # 无关结果比例上升不超过（绝对比例）
    "p95_latency_max_ratio": 2.0,              # P95 延迟不超过原来的 2 倍
    "A_literal_recall_at_5": 1.0000,           # A/literal 保持
    "A_hybrid_recall_at_5": 1.0000,            # A/hybrid 保持
}

GROUPS = ("A", "B", "C")
MODES = ("literal", "fts", "hybrid")
TOP_KS = ("5", "10", "20")


def _mode_block(report: dict, group: str, mode: str) -> dict:
    return report["groups"][group]["modes"][mode]


def _empty_result_rate(rows: list[dict] | None, group: str, mode: str) -> float | None:
    """从逐行实测数据算「SQL 返回 0 候选」比例；report 本身不含该字段。"""
    if not rows:
        return None
    subset = [r for r in rows if r["group"] == group and r["mode"] == mode]
    if not subset:
        return None
    empty = sum(1 for r in subset if not r.get("ranked_chunk_ids"))
    return empty / len(subset)


def corpus_verdict(control_manifest: dict | None,
                   treatment_manifest: dict | None) -> dict[str, Any]:
    """判定两次实验是否「严格同语料」。

    Control 无语料指纹时明确判 unverified —— 历史产物无法证明同语料，
    不得称为严格对照；只有双方都带相同 fingerprint 才判 match。
    """
    def extract(manifest: dict | None) -> dict | None:
        if not isinstance(manifest, dict):
            return None
        fp = manifest.get("corpus_fingerprint")
        if fp is None:
            fp = manifest.get("experiment", {}).get("corpus_fingerprint")
        return fp if isinstance(fp, dict) else None

    control_fp = extract(control_manifest)
    treatment_fp = extract(treatment_manifest)

    if control_fp is None:
        return {
            "status": "unverified",
            "reason": (
                "control manifest has no corpus_fingerprint (frozen 2026-11-24 "
                "run predates fingerprint collection); strict same-corpus "
                "comparison cannot be proven from artifacts. Do NOT claim a "
                "strict controlled experiment."
            ),
            "control_fingerprint": None,
            "treatment_fingerprint": treatment_fp,
        }
    if treatment_fp is None:
        return {
            "status": "unverified",
            "reason": "treatment manifest has no corpus_fingerprint",
            "control_fingerprint": control_fp,
            "treatment_fingerprint": None,
        }
    if control_fp == treatment_fp:
        return {
            "status": "match",
            "reason": "both manifests record an identical corpus fingerprint",
            "control_fingerprint": control_fp,
            "treatment_fingerprint": treatment_fp,
        }
    return {
        "status": "mismatch",
        "reason": "corpus fingerprints differ; NOT a same-corpus comparison",
        "control_fingerprint": control_fp,
        "treatment_fingerprint": treatment_fp,
    }


def _guardrail_results(control: dict, treatment: dict) -> dict[str, Any]:
    """逐条套用冻结护栏，返回 pass/fail/n_a 与实测值。"""
    results: dict[str, Any] = {}

    b5_t = _mode_block(treatment, "B", "fts")["recall_at"].get("5")
    results["B_fts_recall_at_5"] = {
        "threshold": GUARDRAILS["B_fts_recall_at_5_min"],
        "control": _mode_block(control, "B", "fts")["recall_at"].get("5"),
        "treatment": b5_t,
        "status": "n_a" if b5_t is None else (
            "pass" if b5_t >= GUARDRAILS["B_fts_recall_at_5_min"] else "fail"
        ),
    }

    # 无关结果比例上升（取所有 group×mode 的最大增量）
    max_inc, worst = None, None
    for g in GROUPS:
        for m in MODES:
            c = _mode_block(control, g, m).get("irrelevant_result_ratio")
            t = _mode_block(treatment, g, m).get("irrelevant_result_ratio")
            if c is None or t is None:
                continue
            inc = t - c
            if max_inc is None or inc > max_inc:
                max_inc, worst = inc, f"{g}/{m}"
    results["irrelevant_ratio_increase"] = {
        "threshold": GUARDRAILS["irrelevant_ratio_max_increase"],
        "max_increase": max_inc,
        "worst_block": worst,
        "status": "n_a" if max_inc is None else (
            "pass" if max_inc <= GUARDRAILS["irrelevant_ratio_max_increase"] else "fail"
        ),
    }

    # P95 延迟：每个 block 的 treatment <= 2× control
    p95_violations = []
    for g in GROUPS:
        for m in MODES:
            c = _mode_block(control, g, m).get("latency_p95_ms")
            t = _mode_block(treatment, g, m).get("latency_p95_ms")
            if c is None or t is None or c <= 0:
                continue
            ratio = t / c
            if ratio > GUARDRAILS["p95_latency_max_ratio"]:
                p95_violations.append({"block": f"{g}/{m}", "ratio": ratio})
    results["p95_latency_ratio"] = {
        "threshold": GUARDRAILS["p95_latency_max_ratio"],
        "violations": p95_violations,
        "status": "pass" if not p95_violations else "fail",
    }

    for mode in ("literal", "hybrid"):
        key = f"A_{mode}_recall_at_5"
        a5 = _mode_block(treatment, "A", mode)["recall_at"].get("5")
        results[key] = {
            "threshold": GUARDRAILS[key if key in GUARDRAILS else f"A_{mode}_recall_at_5"],
            "treatment": a5,
            "status": "n_a" if a5 is None else (
                "pass" if abs(a5 - GUARDRAILS[f"A_{mode}_recall_at_5"]) < 1e-9 else "fail"
            ),
        }

    return results


def compare(*, control_report: dict, treatment_report: dict | None,
            control_manifest: dict | None = None,
            treatment_manifest: dict | None = None,
            control_rows: list[dict] | None = None,
            treatment_rows: list[dict] | None = None) -> dict[str, Any]:
    """构建 Control / Treatment 对照结果；绝不编造、绝不宣称质量提升。"""
    base: dict[str, Any] = {
        "kind": "b2_control_treatment_comparison",
        "agent_quality_claim": False,
        "claim_note": (
            "候选数量增加 / 空结果率下降不能单独构成检索质量提高；"
            "本对照不调用 LLM，不能宣称完整 Agent 质量提升。"
        ),
        "guardrails_frozen": dict(GUARDRAILS),
        "corpus": corpus_verdict(control_manifest, treatment_manifest),
    }

    if treatment_report is None:
        base["status"] = "awaiting_treatment_data"
        base["note"] = "Treatment 尚未实跑；不产出任何 Recall 数字。"
        return base

    base["status"] = "measured"
    metrics: dict[str, Any] = {}
    for g in GROUPS:
        for m in MODES:
            c = _mode_block(control_report, g, m)
            t = _mode_block(treatment_report, g, m)
            key = f"{g}/{m}"
            entry: dict[str, Any] = {"control": {}, "treatment": {}, "delta": {}}
            for k in TOP_KS:
                cv, tv = c["recall_at"].get(k), t["recall_at"].get(k)
                entry["control"][f"recall_at_{k}"] = cv
                entry["treatment"][f"recall_at_{k}"] = tv
                entry["delta"][f"recall_at_{k}"] = (
                    None if cv is None or tv is None else tv - cv
                )
            for field in (
                "candidate_hit_rate", "irrelevant_result_ratio",
                "latency_p50_ms", "latency_p95_ms", "sql_queries",
                "target_rank_median", "target_rank_found",
                "target_rank_missing", "all_anchor_hit_rate",
            ):
                cv, tv = c.get(field), t.get(field)
                entry["control"][field] = cv
                entry["treatment"][field] = tv
                entry["delta"][field] = (
                    None if cv is None or tv is None else tv - cv
                )
            entry["control"]["empty_result_rate"] = _empty_result_rate(
                control_rows, g, m
            )
            entry["treatment"]["empty_result_rate"] = _empty_result_rate(
                treatment_rows, g, m
            )
            metrics[key] = entry

    base["metrics_table"] = metrics
    base["guardrails"] = _guardrail_results(control_report, treatment_report)
    # C 组必须显式报告实际 R@5/10/20（不参与护栏 pass 判定）
    base["C_group_actual_recall"] = {
        m: {
            k: _mode_block(treatment_report, "C", m)["recall_at"].get(k)
            for k in TOP_KS
        }
        for m in MODES
    }
    return base


def _load_json(path: str | None) -> Any:
    if not path:
        return None
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main() -> int:
    from app.evaluation.agent_quality.b0_report import build_report

    parser = argparse.ArgumentParser(
        description="B-2 Control/Treatment offline comparison (no DB, no LLM)"
    )
    parser.add_argument("--control-rows", required=True)
    parser.add_argument("--treatment-rows", default=None)
    parser.add_argument("--control-manifest", default=None)
    parser.add_argument("--treatment-manifest", default=None)
    parser.add_argument("--query-set", default=str(
        Path(__file__).resolve().parents[1]
        / "evaluation/questions/b0/agent_quality_b0_queries.json"
    ))
    parser.add_argument("--out", default=None)
    args = parser.parse_args()

    qs = _load_json(args.query_set)
    control_rows = _load_json(args.control_rows)
    treatment_rows = _load_json(args.treatment_rows)
    control_report = build_report(control_rows, qs)
    treatment_report = (
        build_report(treatment_rows, qs) if treatment_rows is not None else None
    )

    result = compare(
        control_report=control_report,
        treatment_report=treatment_report,
        control_manifest=_load_json(args.control_manifest),
        treatment_manifest=_load_json(args.treatment_manifest),
        control_rows=control_rows,
        treatment_rows=treatment_rows,
    )

    payload = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(payload, encoding="utf-8")
        print(f"written: {args.out}")
    print(f"status : {result['status']}")
    print(f"corpus : {result['corpus']['status']} — {result['corpus']['reason']}")
    print(f"agent_quality_claim: {result['agent_quality_claim']} (never True here)")
    if result["status"] == "measured":
        print("guardrails:")
        for name, g in result["guardrails"].items():
            print(f"  - {name}: {g['status']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
