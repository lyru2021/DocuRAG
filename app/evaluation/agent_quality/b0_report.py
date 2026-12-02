"""P1-1 / B-0：只读守卫 + 离线基准报告渲染（纯函数，不连数据库）。

两类职责：

1. ``assert_read_only_statement``：基准脚本在执行任何 SQL 前都要过这一关。
   docurag_dev 必须只读；任何 INSERT/UPDATE/DELETE/DDL/VACUUM 直接抛
   ``ReadOnlyViolation`` 中止，而不是"约定不写"就算了。
2. ``build_report`` / ``render_markdown``：把逐查询实测行聚合成
   Recall@5/10/20 对照表、P95、失败分层、无法归因样本等，明确标注
   ``Retrieval Offline Evaluation``，绝不宣称 Agent 质量提升。
"""
from __future__ import annotations

import re
from typing import Any, Iterable

from app.evaluation.agent_quality.b0_queries import (
    CANDIDATE_LIMIT,
    GROUPS,
    RETRIEVAL_MODES,
    TOP_K_VALUES,
    classify_failure,
    empty_report,
    recall_at_k,
)
from app.evaluation.agent_quality.metrics import percentile
from app.evaluation.agent_quality.retrieval_trace import ReadOnlyViolation

# 只读 SQL 允许的首关键字。SET 只允许事务只读/会话特性，且必须显式 READ ONLY。
_READ_FIRST = frozenset({"select", "with", "explain", "show", "set", "begin", "commit", "rollback"})
_WRITE_FIRST = frozenset(
    {
        "insert", "update", "delete", "create", "drop", "alter",
        "truncate", "vacuum", "grant", "revoke", "copy", "merge",
        "reindex", "refresh", "comment", "cluster", "call", "do",
    }
)
_SET_READ_ONLY = re.compile(
    r"^set\s+(?:session\s+characteristics\s+as\s+)?transaction\s+read\s+only\b",
    re.IGNORECASE,
)
_SET_LOCAL_READ_ONLY = re.compile(
    r"^set\s+(?:session\s+)?default_transaction_read_only\s*=\s*(?:on|true|1)\b",
    re.IGNORECASE,
)


def guard_write_statement(sql: str) -> None:
    """连接级守卫：只拒绝「写 / DDL / 多语句」，放行连接初始化等杂项 SET。

    用于 SQLAlchemy ``before_cursor_execute`` 事件——该事件会捕获驱动在
    连接建立阶段发出的 ``SET application_name`` / ``SET client_encoding``
    之类语句，用严格的 ``assert_read_only_statement`` 会误伤。真正的只读
    硬保证是连接级 ``default_transaction_read_only=on``（PostgreSQL 内核
    拒绝任何写，Python 代码无法绕过）；本守卫只是「显式发现即中断」的
    第二层审计，因此只需精准拦截写意图即可。
    """

    if not isinstance(sql, str) or not sql.strip():
        return

    cleaned = sql.strip()
    while cleaned.startswith("--"):
        cleaned = cleaned.split("\n", 1)[-1].strip() if "\n" in cleaned else ""
    cleaned = re.sub(r"^/\*.*?\*/", "", cleaned, flags=re.DOTALL).strip()
    if not cleaned:
        return

    body = cleaned.rstrip(";").strip()
    if ";" in body:
        raise ReadOnlyViolation("multiple SQL statements are not allowed")

    first = body.split(None, 1)[0].lower().rstrip("(")
    if first in _WRITE_FIRST:
        raise ReadOnlyViolation(f"write/DDL statement rejected: {first.upper()}")


def assert_read_only_statement(sql: str) -> None:
    """校验单条 SQL 是只读；否则抛 ``ReadOnlyViolation``。

    只允许 SELECT / WITH / EXPLAIN / SHOW，以及显式只读的 SET、BEGIN、
    COMMIT、ROLLBACK。禁止多语句（分号后还有内容）。

    这是「显式提交的语句」的严格白名单校验（单元测试 + 基准脚本自检用）；
    连接级事件守卫请用 ``guard_write_statement``，避免误伤驱动 SET。
    """

    if not isinstance(sql, str) or not sql.strip():
        raise ReadOnlyViolation("empty SQL statement")

    # 去掉首尾空白与行注释，取首关键字。
    cleaned = sql.strip()
    while cleaned.startswith("--"):
        cleaned = cleaned.split("\n", 1)[-1].strip() if "\n" in cleaned else ""
    cleaned = re.sub(r"^/\*.*?\*/", "", cleaned, flags=re.DOTALL).strip()

    if not cleaned:
        raise ReadOnlyViolation("comment-only SQL statement")

    # 禁止多语句（SQLAlchemy text() 一般也不允许多语句，这里显式兜底）。
    body = cleaned.rstrip(";").strip()
    if ";" in body:
        raise ReadOnlyViolation("multiple SQL statements are not allowed")

    first = body.split(None, 1)[0].lower().rstrip("(")
    if first in _WRITE_FIRST:
        raise ReadOnlyViolation(f"write/DDL statement rejected: {first.upper()}")
    if first not in _READ_FIRST:
        raise ReadOnlyViolation(f"unsupported statement: {first.upper()}")

    if first == "set":
        if not (_SET_READ_ONLY.match(body) or _SET_LOCAL_READ_ONLY.match(body)):
            raise ReadOnlyViolation("only read-only SET is allowed")
    if first == "begin":
        if "read only" not in body.lower():
            # 允许纯 BEGIN（由连接层 SET 保证只读），但不允许 BEGIN READ WRITE。
            if "read write" in body.lower():
                raise ReadOnlyViolation("BEGIN READ WRITE is rejected")


# ---------------------------------------------------------------------------
# 报告聚合
# ---------------------------------------------------------------------------


def _mean(values: Iterable[float]) -> float | None:
    items = list(values)
    return sum(items) / len(items) if items else None


def _ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def build_report(rows: list[dict[str, Any]], query_set: dict[str, Any]) -> dict[str, Any]:
    """把逐查询实测行聚合成完整报告。

    ``rows`` 每条需含：``query_id / group / mode / target_chunk_id /
    candidate_chunk_ids / ranked_chunk_ids / elapsed_ms / sql_queries /
    tool_calls / pool_full / error_type``。
    没有 rows 时返回 awaiting_benchmark_data 骨架（不编造数字）。
    """

    report = empty_report(query_set)
    if not rows:
        report["n_rows"] = 0
        return report

    report["status"] = "measured"
    report["n_rows"] = len(rows)
    report["candidate_limit"] = CANDIDATE_LIMIT

    by_group_mode: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        key = (str(row["group"]), str(row["mode"]))
        by_group_mode.setdefault(key, []).append(row)

    for group in GROUPS:
        for mode in RETRIEVAL_MODES:
            subset = by_group_mode.get((group, mode), [])
            block = report["groups"][group]["modes"][mode]
            if not subset:
                block["status"] = "awaiting_benchmark_data"
                continue

            block["status"] = "measured"
            block["n_queries"] = len(subset)
            latencies = [float(r.get("elapsed_ms") or 0.0) for r in subset]
            block["latency_p50_ms"] = percentile(latencies, 50)
            block["latency_p95_ms"] = percentile(latencies, 95)
            block["sql_queries"] = sum(int(r.get("sql_queries") or 0) for r in subset)
            block["tool_calls"] = sum(int(r.get("tool_calls") or 0) for r in subset)
            block["errors"] = sum(1 for r in subset if r.get("error_type"))

            for k in TOP_K_VALUES:
                hits = [
                    recall_at_k(
                        [int(x) for x in r.get("ranked_chunk_ids", [])],
                        int(r["target_chunk_id"]),
                        k,
                    )
                    for r in subset
                ]
                block["recall_at"][str(k)] = _ratio(sum(hits), len(hits))

            cand_hits = [
                int(
                    int(r["target_chunk_id"])
                    in {int(x) for x in r.get("candidate_chunk_ids", [])}
                )
                for r in subset
            ]
            block["candidate_hit_rate"] = _ratio(sum(cand_hits), len(cand_hits))

            # 无关结果比例：以 1 - 命中数/返回数 作代理（返回数按候选池计）。
            irrelevant = []
            for r in subset:
                returned = [int(x) for x in r.get("ranked_chunk_ids", [])]
                if returned:
                    hits = sum(1 for x in returned if x == int(r["target_chunk_id"]))
                    irrelevant.append(1.0 - hits / len(returned))
            block["irrelevant_result_ratio"] = _mean(irrelevant)

            ranks = []
            for r in subset:
                ordered = [int(x) for x in r.get("ranked_chunk_ids", [])]
                try:
                    ranks.append(ordered.index(int(r["target_chunk_id"])) + 1)
                except ValueError:
                    pass
            block["target_rank_median"] = percentile(ranks, 50)
            block["target_rank_found"] = len(ranks)
            block["target_rank_missing"] = len(subset) - len(ranks)

            # 失败分层：以最大 top-k（20）为准，分候选 / 排序 / 证据池截断。
            layers = {"hit": 0, "ranking": 0, "candidate": 0, "evidence_pool_truncated": 0}
            for r in subset:
                layer = classify_failure(
                    target=int(r["target_chunk_id"]),
                    candidate_chunk_ids=[int(x) for x in r.get("candidate_chunk_ids", [])],
                    ranked_chunk_ids=[int(x) for x in r.get("ranked_chunk_ids", [])],
                    k=max(TOP_K_VALUES),
                    pool_full=bool(r.get("pool_full")),
                )
                layers[layer] += 1
            block["failure_layers"] = layers

            # 全锚点命中率：按 case 聚合，该题所有锚点都命中才算 1。
            by_case: dict[str, list[int]] = {}
            for r in subset:
                by_case.setdefault(str(r.get("case_id", r["query_id"])), []).append(
                    recall_at_k(
                        [int(x) for x in r.get("ranked_chunk_ids", [])],
                        int(r["target_chunk_id"]),
                        max(TOP_K_VALUES),
                    )
                )
            all_hits = [int(all(values)) for values in by_case.values()]
            block["all_anchor_hit_rate"] = _ratio(sum(all_hits), len(all_hits))

        # 组级 status：仅当该组三个 mode 全部 measured 才推进为 measured。
        # 部分/无数据保持骨架的 awaiting_benchmark_data，避免误标（缺陷①）。
        if all(
            report["groups"][group]["modes"][m]["status"] == "measured"
            for m in RETRIEVAL_MODES
        ):
            report["groups"][group]["status"] = "measured"

    # 无法归因样本：A 组（原文上界）三种模式都不命中，说明连原文都找不回，
    # 只能归为 Anchor/Corpus 或 Parsing 问题，离线基准无法进一步细分。
    unattributable: list[str] = []
    a_rows = by_group_mode.get(("A", "literal"), [])
    for r in a_rows:
        qid = str(r["query_id"])
        others = [
            (group, mode)
            for (group, mode), group_rows in by_group_mode.items()
            if any(str(x["query_id"]) == qid for x in group_rows)
        ]
        if not others:
            unattributable.append(qid)
    report["unattributable_sample_count"] = len(unattributable)
    report["unattributable_note"] = (
        "离线基准只能测 SQL 候选 / 排序 / top-k；Query Planning（模型自选词）"
        "和真实工具调用参数在离线固定查询里不可观测，不能归因。"
    )
    return report


def render_markdown(report: dict[str, Any]) -> str:
    """渲染对照表；awaiting 状态只写 n/a，不写任何编造数字。"""

    lines: list[str] = []
    lines.append("# P1-1 / B-0 检索离线基准报告")
    lines.append("")
    lines.append(f"- 类型：**{report['evaluation_kind']}**")
    lines.append(f"- 状态：`{report['status']}`")
    lines.append(f"- Agent 质量结论：{report['agent_quality_claim']}（不得据此宣称质量提升）")
    lines.append(f"- 题集指纹：`{report['dataset_sha256']}`")
    lines.append(f"- 查询集指纹：`{report['query_set_sha256']}`")
    lines.append(f"- top-k：{report['top_k_values']}；模式：{report['modes']}")
    lines.append("")
    lines.append("> A 组为锚点原文上界，**不是**真实用户查询召回率；三组独立报告。")
    lines.append("")

    lines.append("## Recall@5 / @10 / @20 对照")
    lines.append("")
    lines.append("| 组 | 模式 | Recall@5 | Recall@10 | Recall@20 | 候选命中率 | 全锚点命中率 | P50(ms) | P95(ms) | SQL次数 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for group in GROUPS:
        for mode in RETRIEVAL_MODES:
            block = report["groups"][group]["modes"][mode]

            def fmt(value):
                return "n/a" if value is None else f"{value:.4f}" if isinstance(value, float) else str(value)

            recalls = block["recall_at"]
            lines.append(
                "| {g} | {m} | {r5} | {r10} | {r20} | {ch} | {ah} | {p50} | {p95} | {sql} |".format(
                    g=group, m=mode,
                    r5=fmt(recalls.get("5")), r10=fmt(recalls.get("10")),
                    r20=fmt(recalls.get("20")),
                    ch=fmt(block.get("candidate_hit_rate")),
                    ah=fmt(block.get("all_anchor_hit_rate")),
                    p50=fmt(block.get("latency_p50_ms")),
                    p95=fmt(block.get("latency_p95_ms")),
                    sql=fmt(block.get("sql_queries")),
                )
            )
    lines.append("")

    lines.append("## 失败分层（以 @20 为准）")
    lines.append("")
    lines.append("| 组 | 模式 | hit | ranking | candidate | evidence_pool_truncated |")
    lines.append("|---|---|---|---|---|---|")
    for group in GROUPS:
        for mode in RETRIEVAL_MODES:
            layers = report["groups"][group]["modes"][mode]["failure_layers"]
            vals = [layers[k] for k in ("hit", "ranking", "candidate", "evidence_pool_truncated")]
            lines.append(
                f"| {group} | {mode} | " + " | ".join("n/a" if v is None else str(v) for v in vals) + " |"
            )
    lines.append("")
    lines.append("## 两种 Recall 的边界")
    lines.append("")
    lines.append(report["comparison_to_agent_baseline"]["note"])
    lines.append(
        f"- M6-B 冻结：anchors_hit {report['comparison_to_agent_baseline']['m6b_anchors_hit']}"
        f"/{report['comparison_to_agent_baseline']['m6b_anchors_expected']}"
        f" = {report['comparison_to_agent_baseline']['m6b_evidence_recall_micro']:.4f}"
        "（Agent Collected Evidence Recall，受 max_evidence=10 与工具预算约束）。"
    )
    lines.append("")
    lines.append("## 局限")
    lines.append("")
    for item in report["limitations"]:
        lines.append(f"- {item}")
    lines.append("")
    return "\n".join(lines)
