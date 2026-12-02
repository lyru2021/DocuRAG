"""P1-1 / B-0：离线检索基准 runner（docurag_dev 强制只读）。

在 WSL 项目根目录执行，由用户运行（本脚本不在 Windows 侧连库）：

    .venv/bin/python -m scripts.run_b0_retrieval_benchmark \\
        --run-id b0-20261123-wsl1

    # 冒烟：只跑每组前 5 条，验证链路
    .venv/bin/python -m scripts.run_b0_retrieval_benchmark \\
        --run-id b0-smoke --max-queries 5

    # 不连库，从已有 rows 重建报告（自动派生 <run>-recompute 独立 stem，
    # 写独立 .recompute.json sidecar，绝不覆盖实跑 .manifest.json）
    .venv/bin/python -m scripts.run_b0_retrieval_benchmark \\
        --from-rows evaluation/results/agent_quality_b0_<run>.rows.json

硬约束（对应 B-0 任务书）：

* **docurag_dev 强制只读**。连接级 ``default_transaction_read_only=on``
  （PostgreSQL 内核拒绝任何写），叠加 ``before_cursor_execute`` 应用层守卫
  ``assert_read_only_statement``（显式审计、拦多语句 / DDL / 非只读 SET）。
  两层都不可被脚本绕过；写入型测试只允许在 ``docurag_test``。
* **不调用任何模型 / 付费 API**。只跑 SQL 检索 + 现有 RRF。
* **不改检索算法、不改 limit**。``candidate_limit=20`` 只用于离线 Recall@k
  截断，生产 ``SearchChunksArgs.limit``（1..5）保持不动。
* **区分两种 Recall**。报告明确标注 PostgreSQL Retrieval Recall 与
  Agent Collected Evidence Recall（M6-B 54.2%）分母不同，不可混用。
* **没有实测数据不得宣称优化有效**。``--from-rows`` 无行 / 冒烟样本
  都如实标 awaiting/measured，绝不填编造数字。
* **不修改任何 P0-4 冻结产物**。只读题集 / 快照 / Manifest；只新增
  ``evaluation/results/agent_quality_b0_*`` 派生文件。

产出（``--run-id`` 决定文件名）：
    agent_quality_b0_<run>.rows.json     逐查询实测行（原始，可复算）
    agent_quality_b0_<run>.report.json   聚合报告
    agent_quality_b0_<run>.report.md     对照表
    agent_quality_b0_<run>.manifest.json 环境 / 哈希 / 只读校验记录
"""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "evaluation/results"
QUERY_SET = ROOT / "evaluation/questions/b0/agent_quality_b0_queries.json"
SNAPSHOT = ROOT / "evaluation/results/agent_quality_aq-20261123-192908.json"
SNAPSHOT_SHA256_PREFIX = "00ed2cdb"  # M6-B 冻结字节口径


def _canonical(payload: dict) -> str:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def load_query_set(path: Path) -> dict:
    """加载固定查询集并校验自洽指纹。"""
    from app.evaluation.agent_quality.b0_queries import _canonical as qs_canonical, _sha256

    data = json.loads(path.read_text(encoding="utf-8"))
    stated = data["query_set_sha256"]
    body = {k: v for k, v in data.items() if k != "query_set_sha256"}
    if _sha256(qs_canonical(body)) != stated:
        raise RuntimeError("query_set_sha256 mismatch: fixed query set was modified")
    return data


def verify_frozen_inputs() -> str:
    """校验 M6-B 快照字节未变，返回其 sha256。"""

    sha = hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest()
    if not sha.startswith(SNAPSHOT_SHA256_PREFIX):
        raise RuntimeError(
            f"M6-B snapshot bytes changed ({sha}); refusing to run benchmark"
        )
    return sha


def recompute_run_id(run_id: str) -> str:
    """为 ``--from-rows`` 派生独立输出 stem，绝不复用实跑 run_id。

    实跑 manifest 是「只读守卫已启用」的审计记录，离线重算不得覆盖它；
    用 ``-recompute`` 后缀隔离报告与 sidecar，保证原始产物字节不变。
    已是 recompute stem 时不重复叠加，保持确定性。
    """
    suffix = "-recompute"
    if run_id.endswith(suffix):
        return run_id
    return f"{run_id}{suffix}"


# ---------------------------------------------------------------------------
# 只读连接 + 应用层 SQL 守卫
# ---------------------------------------------------------------------------


def build_read_only_engine(database_url: str):
    """创建强制只读的 engine，并对每条 SQL 挂只读守卫。

    第一层：libpq ``default_transaction_read_only=on``，PostgreSQL 内核
    层面拒绝 INSERT/UPDATE/DELETE/DDL（无法被 Python 代码绕过）。
    第二层：``before_cursor_execute`` 事件对每条 statement 调
    ``assert_read_only_statement``，显式审计并拦多语句 / 非只读 SET。
    """
    from sqlalchemy import create_engine, event
    from sqlalchemy.engine import make_url

    if make_url(database_url).database != "docurag_dev":
        raise RuntimeError(
            "B-0 offline benchmark MUST connect to docurag_dev (read-only). "
            "Write-capable tests belong in docurag_test."
        )

    engine = create_engine(
        database_url,
        pool_pre_ping=True,
        connect_args={"options": "-c default_transaction_read_only=on"},
    )

    from app.evaluation.agent_quality.b0_report import guard_write_statement

    @event.listens_for(engine, "before_cursor_execute")
    def _read_only_guard(conn, cursor, statement, parameters, context, executemany):
        # 连接级硬保证是 default_transaction_read_only=on（PG 内核拒绝写）。
        # 这里只精准拦截写 / DDL / 多语句并显式中断，不误伤驱动初始化 SET。
        guard_write_statement(statement)

    return engine


def confirm_read_only(db) -> bool:
    """向 PostgreSQL 查询当前事务只读状态，fail-closed。"""
    from sqlalchemy import text

    value = db.execute(
        text("SHOW transaction_read_only")
    ).scalar()
    return str(value).strip().lower() == "on"


def collect_corpus_fingerprint(db) -> dict:
    """只读采集语料指纹，用于 Control / Treatment 同语料核对（B-2）。

    单条 SELECT：parsed 文档数、chunk 总数、内容指纹（长度/ID 聚合的 md5）。
    绝不写库；语句可被 ``assert_read_only_statement`` / ``guard_write_statement``
    放行。内容指纹是轻量聚合而非全表 hash，避免大表 string_agg 开销。
    """
    from sqlalchemy import text

    statement = text(
        "SELECT "
        "(SELECT count(*) FROM documents WHERE parse_status = 'parsed') "
        "  AS parsed_documents, "
        "(SELECT count(*) FROM chunks) AS total_chunks, "
        "md5("
        "  coalesce((SELECT sum(id) FROM chunks), 0)::text || ':' || "
        "  coalesce((SELECT sum(length(content)) FROM chunks), 0)::text || ':' || "
        "  (SELECT count(*) FROM chunks)::text"
        ") AS content_md5"
    )
    row = db.execute(statement).mappings().one()
    return {
        "parsed_documents": int(row["parsed_documents"]),
        "total_chunks": int(row["total_chunks"]),
        "content_md5": str(row["content_md5"]),
    }


def run_corpus_fingerprint(engine) -> dict:
    """在只读事务里采集语料指纹（实跑分支调用，写进 manifest）。"""
    from sqlalchemy.orm import Session

    with Session(engine) as db:
        if not confirm_read_only(db):
            raise RuntimeError("transaction is not READ ONLY; aborting")
        return collect_corpus_fingerprint(db)


# ---------------------------------------------------------------------------
# 实测：把生产检索入口注入 b0_runner
# ---------------------------------------------------------------------------


def run_against_database(engine, query_set: dict, *, groups, modes, max_queries,
                         fts_or_enabled: bool = False):
    """在只读事务里跑完固定查询集，返回实测行。

    ``fts_or_enabled`` 默认关闭（B-2 实验开关）：关闭时 FTS 走原 AND 语义，
    与 B-0 Control 完全一致；Treatment 显式开启才用 OR。除该开关外，查询集、
    文档范围、top-k、语料、测量方法全部不变。
    """
    from sqlalchemy.orm import Session
    from app.services.search_service import SearchService
    from app.evaluation.agent_quality import b0_runner

    with Session(engine) as db:
        if not confirm_read_only(db):
            raise RuntimeError(
                "transaction is not READ ONLY; aborting benchmark "
                "(docurag_dev must be read-only)"
            )

        service = SearchService(db, fts_or_enabled=fts_or_enabled)

        def search_fn(query, mode, document_id, limit):
            # 复用生产统一入口：内部是 ChunkSearchRepository.search 的
            # literal/fts SQL（均 SELECT），再补文档标题（也是 SELECT）。
            return service.search_chunks(
                query,
                mode=mode,
                document_id=document_id,
                limit=limit,
            )

        return b0_runner.run_query_set(
            search_fn,
            query_set,
            modes=modes,
            groups=groups,
            max_queries=max_queries,
            on_progress=lambda done, total, row: (
                print(f"\r  [{done}/{total}] {row['query_id']} {row['mode']}",
                      end="", flush=True)
                if done % 20 == 0 or done == total else None
            ),
        )


# ---------------------------------------------------------------------------
# 输出（快照 / 派生分离：rows 是原始，report 可 --from-rows 重算）
# ---------------------------------------------------------------------------


def write_outputs(run_id: str, rows: list[dict], query_set: dict,
                  *, snapshot_sha: str, database: str,
                  read_only: bool, sql_guard: bool, from_rows: bool,
                  fts_or_enabled: bool = False,
                  corpus_fingerprint: dict | None = None):
    from app.evaluation.agent_quality.b0_report import build_report, render_markdown

    RESULTS.mkdir(parents=True, exist_ok=True)
    stem = f"agent_quality_b0_{run_id}"

    rows_path = RESULTS / f"{stem}.rows.json"
    report_json = RESULTS / f"{stem}.report.json"
    report_md = RESULTS / f"{stem}.report.md"
    manifest_path = RESULTS / f"{stem}.manifest.json"

    report = build_report(rows, query_set)

    # rows 只在实跑时写；--from-rows 时保留原 rows 不动。
    if not from_rows:
        rows_path.write_text(
            json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    report_json.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    report_md.write_text(render_markdown(report), encoding="utf-8")

    manifest = {
        "kind": "b0_retrieval_benchmark_manifest",
        "run_id": run_id,
        "evaluation_kind": "Retrieval Offline Evaluation",
        "agent_quality_claim": False,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "from_rows_recompute": from_rows,
        "database": database,
        "read_only_enforced": read_only,
        "sql_guard_enforced": sql_guard,
        "query_set_sha256": query_set["query_set_sha256"],
        "dataset_sha256": query_set["dataset_sha256"],
        "m6b_snapshot_sha256": snapshot_sha,
        "m6b_snapshot_unmodified": snapshot_sha.startswith(SNAPSHOT_SHA256_PREFIX),
        "frozen_p0_4_artifacts_modified": False,
        "n_rows": len(rows),
        "report_status": report["status"],
        "experiment": {
            "fts_or_enabled": bool(fts_or_enabled),
            "corpus_fingerprint": corpus_fingerprint,
        },
        "environment": {
            "python_version": sys.version,
            "platform": platform.platform(),
        },
        "boundaries": [
            "A 组是锚点原文上界，不是真实用户查询召回率。",
            "PostgreSQL Retrieval Recall 与 Agent Collected Evidence Recall "
            "分母不同，禁止作为同一指标比较。",
            "离线基准不调用 LLM，不能据此宣称完整 Agent 质量提高。",
            "docurag_dev 全程只读；写入型测试只允许 docurag_test。",
        ],
    }
    if from_rows:
        # 离线重算：绝不写 / 覆盖实跑 manifest；改为独立 sidecar。
        # 实跑 stem 的 .manifest.json 是只读守卫的审计记录，必须原样保留。
        manifest["artifact_kind"] = "recompute_sidecar"
        manifest["note"] = (
            "derived from an existing rows.json (no DB connection); "
            "the real-run manifest is intentionally NOT modified"
        )
        manifest_out = RESULTS / f"{stem}.recompute.json"
    else:
        manifest_out = manifest_path
    manifest_out.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return rows_path, report_json, report_md, manifest_out, report


def main() -> int:
    parser = argparse.ArgumentParser(
        description="B-0 offline retrieval benchmark (docurag_dev read-only)"
    )
    parser.add_argument(
        "--run-id", default=None,
        help="output file stem suffix; default = UTC timestamp",
    )
    parser.add_argument("--query-set", default=str(QUERY_SET))
    parser.add_argument(
        "--from-rows", default=None,
        help="rebuild report from an existing rows.json (no DB connection)",
    )
    parser.add_argument(
        "--database-url", default=None,
        help="override DATABASE_URL; MUST still resolve to docurag_dev",
    )
    parser.add_argument(
        "--groups", default="A,B,C",
        help="comma-separated groups to run (default A,B,C)",
    )
    parser.add_argument(
        "--modes", default="literal,fts,hybrid",
        help="comma-separated modes (default literal,fts,hybrid)",
    )
    parser.add_argument(
        "--max-queries", type=int, default=None,
        help="smoke cap: only first N queries per group (default = all)",
    )
    parser.add_argument(
        "--fts-or", action="store_true",
        help="B-2 Treatment: enable FTS OR strategy (default OFF = Control AND). "
             "This is the ONLY experimental variable; use an independent --run-id.",
    )
    args = parser.parse_args()

    run_id = args.run_id or datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    groups = tuple(g.strip() for g in args.groups.split(",") if g.strip())
    modes = tuple(m.strip() for m in args.modes.split(",") if m.strip())

    query_set = load_query_set(Path(args.query_set))
    snapshot_sha = verify_frozen_inputs()
    print(f"query_set   : {query_set['version']} / {query_set['n_queries']} queries / "
          f"sha {query_set['query_set_sha256'][:12]}...")
    print(f"snapshot    : {snapshot_sha[:16]}... (M6-B, unchanged)")

    # ---------- 从已有 rows 重建报告：不连库 ----------
    if args.from_rows:
        rows = json.loads(Path(args.from_rows).read_text(encoding="utf-8"))
        derived_id = recompute_run_id(run_id)
        print(f"from-rows   : {len(rows)} rows (no DB connection)")
        print(f"recompute-id: {derived_id} (independent of real-run manifest)")
        outputs = write_outputs(
            derived_id, rows, query_set,
            snapshot_sha=snapshot_sha, database="n/a (recompute)",
            read_only=False, sql_guard=False, from_rows=True,
        )
        report = outputs[-1]
        print(f"report      : {report['status']} / n_rows={len(rows)}")
        print(f"written     : {outputs[1].name}, {outputs[2].name}, {outputs[3].name}")
        return 0

    # ---------- 实跑：连 docurag_dev（只读） ----------
    if args.database_url:
        database_url = args.database_url
    else:
        from app.core.config import get_settings
        database_url = get_settings().DATABASE_URL

    engine = build_read_only_engine(database_url)
    try:
        print(f"database    : {engine.url.database} (read-only enforced)")
        print(f"groups      : {groups} / modes: {modes} / "
              f"max_queries: {args.max_queries or 'ALL'}")
        print(f"fts_or      : {bool(args.fts_or)} "
              f"({'TREATMENT' if args.fts_or else 'CONTROL / default AND'})")
        fingerprint = run_corpus_fingerprint(engine)
        print(f"corpus_fp   : parsed_docs={fingerprint['parsed_documents']} "
              f"chunks={fingerprint['total_chunks']} "
              f"md5={fingerprint['content_md5'][:12]}...")
        rows = run_against_database(
            engine, query_set,
            groups=groups, modes=modes, max_queries=args.max_queries,
            fts_or_enabled=bool(args.fts_or),
        )
        database_label = engine.url.database
    finally:
        print()  # 结束进度行
        engine.dispose()

    outputs = write_outputs(
        run_id, rows, query_set,
        snapshot_sha=snapshot_sha, database=database_label,
        read_only=True, sql_guard=True, from_rows=False,
        fts_or_enabled=bool(args.fts_or),
        corpus_fingerprint=fingerprint,
    )
    report = outputs[-1]
    print(f"report      : {report['status']} / n_rows={len(rows)}")
    print("written     :")
    for path in outputs[:4]:
        print(f"  - {path.name}")
    print("\n提醒：A 组是锚点原文上界，不是用户查询召回率；本基准不调用 LLM，"
          "不得据此宣称 Agent 质量提升。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
