"""把一个文件夹里的 PDF 批量导入语料库（同步解析，不依赖 Celery worker）。

为什么不直接用 ``POST /papers/upload``：那条路由只把任务写进 PostgreSQL 再
``apply_async`` 到 Redis，真正的解析在 Celery worker 里。本地一次性补语料时
worker 往往没起，任务就会一直 ``pending``，接口返回 202 却什么都没发生。
本脚本复用 Worker 的函数体（``process_paper_task.run``）同步跑完，链路与线上
一致——认领租约、解析页面、写 chunk、标记 completed——只是不经过消息队列。

去重：按 ``content_hash``（PDF 字节的 sha256）比对既有文档。重复的文件直接跳过，
不会因为同名再产生一条「有文档没有 chunk」的空行。

用法：

    cd ~/projects/docurag

    # 0. 先数一遍：有多少 PDF、多少已在库里、本次会导入多少（不写库）
    .venv/bin/python -m scripts.ingest_pdf_folder \
        --folder /path/to/pdfs --dry-run

    # 1. 只导前 3 篇，确认解析质量
    .venv/bin/python -m scripts.ingest_pdf_folder \
        --folder /path/to/pdfs --limit 3

    # 2. 全量
    .venv/bin/python -m scripts.ingest_pdf_folder \
        --folder /path/to/pdfs

注意：``/papers/upload`` 有 10 MiB 上限，本脚本**不施加**这个限制——文件已经在
磁盘上，不是网络上传，限制它的意义只是拒绝掉本来就在的文件。确实要卡大小用
``--max-size-mib``。

失败不中断：单篇解析失败（扫描版没有文字层、PDF 损坏）记为 failed 并继续下一
篇，最后一并汇总。扫描版需要 OCR，本项目没有 OCR 依赖，这是已知边界。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


# ---------------------------------------------------------------------------
# 纯函数：可离线单测，不碰数据库
# ---------------------------------------------------------------------------


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def select_pdf_files(folder: Path, recursive: bool = False) -> list[Path]:
    """列出文件夹内的 PDF，按文件名排序（稳定顺序 = 可复现的导入批次）。"""

    if not folder.is_dir():
        raise NotADirectoryError(f"Not a directory: {folder}")

    # 不能直接用 glob("*.pdf")：Linux 下 glob 区分大小写，".PDF" 会被漏掉。
    # 先枚举再按后缀过滤，语义与 Windows 上的预期一致。
    candidates = folder.rglob("*") if recursive else folder.iterdir()

    files = [
        path
        for path in candidates
        if path.is_file() and path.suffix.lower() == ".pdf"
    ]

    return sorted(files, key=lambda path: path.name.lower())


@dataclass
class BatchPlan:
    to_ingest: list[Path] = field(default_factory=list)
    duplicates: list[Path] = field(default_factory=list)
    oversized: list[Path] = field(default_factory=list)


def plan_batch(
    files: list[Path],
    existing_hashes: set[str],
    limit: int | None = None,
    max_size_bytes: int | None = None,
) -> BatchPlan:
    """决定这一批导入哪些文件。

    ``existing_hashes`` 由调用方从库里查出（``content_hash`` 非空的文档），
    这里只做集合比对，所以去重逻辑可以离线验证。
    """

    plan = BatchPlan()
    seen_in_batch: set[str] = set()

    for path in files:
        if max_size_bytes is not None and path.stat().st_size > max_size_bytes:
            plan.oversized.append(path)
            continue

        digest = sha256_bytes(path.read_bytes())

        # 库里已有，或本批次里已经出现过同一份内容（同名副本），都跳过。
        if digest in existing_hashes or digest in seen_in_batch:
            plan.duplicates.append(path)
            continue

        if limit is not None and len(plan.to_ingest) >= limit:
            # 达到上限后不再消耗 IO；剩下的文件留给下一次运行。
            break

        seen_in_batch.add(digest)
        plan.to_ingest.append(path)

    return plan


# ---------------------------------------------------------------------------
# 需要数据库的部分
# ---------------------------------------------------------------------------


def _existing_content_hashes() -> set[str]:
    from sqlalchemy import select

    from app.db.session import SessionLocal
    from app.models.document import Document

    with SessionLocal() as db:
        rows = db.scalars(
            select(Document.content_hash).where(Document.content_hash.is_not(None))
        ).all()

    return {row for row in rows if row}


def _ingest_one(path: Path) -> dict:
    """导入单篇：建文档 + 建任务（同一事务提交），再同步执行 Worker 函数体。"""

    from app.services.async_upload_service import AsyncUploadService
    from app.worker.paper_tasks import process_paper_task
    from app.db.session import SessionLocal

    pdf_bytes = path.read_bytes()

    with SessionLocal() as db:
        document, task_id = AsyncUploadService(db).create_paper_job(
            filename=path.name,
            pdf_bytes=pdf_bytes,
        )
        document_id = document.id

    # 同步执行：apply_async 会在这里变成直接调用，不经过 Redis。
    result = process_paper_task.run(task_id)

    return {
        "document_id": document_id,
        "task_id": task_id,
        "status": (result or {}).get("status", "unknown"),
        "chunk_count": (result or {}).get("chunk_count"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="批量导入 PDF 文件夹到语料库（同步解析）",
    )
    parser.add_argument("--folder", required=True, help="PDF 所在目录")
    parser.add_argument("--limit", type=int, default=None, help="本次最多导入多少篇")
    parser.add_argument("--dry-run", action="store_true", help="只列计划，不写库")
    parser.add_argument("--recursive", action="store_true", help="递归子目录")
    parser.add_argument(
        "--max-size-mib",
        type=float,
        default=None,
        help="超过该大小的 PDF 跳过（默认不限制）",
    )
    parser.add_argument(
        "--report",
        default=None,
        help="结果 JSON 路径（默认 evaluation/results/corpus_ingest_<ts>.json）",
    )
    args = parser.parse_args(argv)

    folder = Path(args.folder).expanduser()

    try:
        files = select_pdf_files(folder, recursive=args.recursive)
    except NotADirectoryError as exc:
        print(f"ERROR: {exc}")
        return 2

    max_size_bytes = (
        int(args.max_size_mib * 1024 * 1024)
        if args.max_size_mib is not None
        else None
    )

    plan = plan_batch(
        files,
        existing_hashes=_existing_content_hashes(),
        limit=args.limit,
        max_size_bytes=max_size_bytes,
    )

    print(f"Folder: {folder}")
    print(f"PDF found      : {len(files)}")
    print(f"Already in DB  : {len(plan.duplicates)}")
    if plan.oversized:
        print(f"Oversized skip : {len(plan.oversized)}")
    print(f"To ingest      : {len(plan.to_ingest)}")

    if args.dry_run:
        for path in plan.to_ingest:
            print(f"  + {path.name}")
        print("dry-run: nothing written")
        return 0

    if not plan.to_ingest:
        print("Nothing to do.")
        return 0

    started = datetime.now()
    rows: list[dict] = []

    for index, path in enumerate(plan.to_ingest, start=1):
        size_mib = path.stat().st_size / 1024 / 1024

        try:
            outcome = _ingest_one(path)
            rows.append({"filename": path.name, "size_mib": round(size_mib, 2), **outcome})
            print(
                f"[{index}/{len(plan.to_ingest)}] OK   {path.name} "
                f"-> doc {outcome['document_id']} "
                f"({outcome['status']}, {outcome['chunk_count']} chunks)"
            )
        except Exception as exc:  # noqa: BLE001 - 单篇失败不能中断整批
            rows.append(
                {
                    "filename": path.name,
                    "size_mib": round(size_mib, 2),
                    "status": "failed",
                    "error_type": type(exc).__name__,
                    "error_message": str(exc),
                }
            )
            print(f"[{index}/{len(plan.to_ingest)}] FAIL {path.name}: {type(exc).__name__}: {exc}")

    finished = datetime.now()

    ok = [row for row in rows if row.get("status") == "completed"]
    summary = {
        "folder": str(folder),
        "started_at": started.isoformat(timespec="seconds"),
        "finished_at": finished.isoformat(timespec="seconds"),
        "elapsed_seconds": round((finished - started).total_seconds(), 1),
        "pdf_found": len(files),
        "skipped_duplicate": len(plan.duplicates),
        "skipped_oversized": len(plan.oversized),
        "attempted": len(rows),
        "completed": len(ok),
        "failed": len(rows) - len(ok),
        "chunks_total": sum(row.get("chunk_count") or 0 for row in ok),
        "documents": rows,
    }

    report_path = Path(
        args.report
        or f"evaluation/results/corpus_ingest_{started.strftime('%Y%m%d_%H%M%S')}.json"
    )
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print()
    print(
        f"Done: {summary['completed']} completed, {summary['failed']} failed, "
        f"{summary['chunks_total']} chunks in {summary['elapsed_seconds']}s"
    )
    print(f"Report: {report_path}")

    # 有失败时用非 0 退出码，方便脚本化判断；已成功的不会回滚。
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
