"""校验 v2 题集：每个证据锚点必须能在库里唯一解析。

为什么单独一个脚本，而不是塞进主评测脚本：

- **免费**。锚点解析只读 PostgreSQL，不调模型，可以在每次改题后立刻跑。
- **早失败**。锚点写错（少一个字、换了大小写）在评测阶段会表现为
  "Evidence Recall = 0"，看起来像检索不行，其实是题错了。这里直接报出
  是哪道题的哪条锚点、以及"只差空白"这类常见原因。
- **可回填页码**。页码由 chunk 的 ``page_start`` 决定，手写必然有偏差；
  ``--write-pages`` 用它覆盖题集里的 ``null``，只填不猜。

用法：

    .venv/bin/python -m scripts.verify_agent_quality_dataset
    .venv/bin/python -m scripts.verify_agent_quality_dataset --write-pages

退出码非 0 表示有锚点解析失败，此时不要往下跑评测。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

from app.evaluation.agent_quality.anchors import (  # noqa: E402
    AnchorResolutionError,
    ChunkRow,
    resolve_one,
)
from app.evaluation.agent_quality.dataset import load_dataset  # noqa: E402


DEFAULT_DATASET = Path("evaluation/questions/v2/agent_quality_v2.json")


def _fetch_rows(conn, document_id: int) -> list[ChunkRow]:
    with conn.cursor() as cur:
        cur.execute(
            """
            select id, chunk_index, page_start, content
            from chunks
            where document_id = %s
            order by chunk_index
            """,
            (document_id,),
        )
        rows = cur.fetchall()

    return [
        ChunkRow(chunk_id=row[0], chunk_index=row[1], page=row[2], content=row[3])
        for row in rows
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验 v2 题集的证据锚点")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET))
    parser.add_argument(
        "--write-pages",
        action="store_true",
        help="把解析出的真实页码写回题集（只覆盖 page 字段）",
    )
    args = parser.parse_args(argv)

    import psycopg

    dsn = os.environ.get("DATABASE_URL", "").replace("postgresql+psycopg://", "postgresql://")

    if not dsn:
        print("ERROR: DATABASE_URL is not configured")
        return 2

    dataset = load_dataset(args.dataset)
    raw = json.loads(Path(args.dataset).read_text(encoding="utf-8"))

    total = 0
    failures: list[str] = []
    page_updates: dict[tuple[str, int], int] = {}
    page_mismatches: list[str] = []

    with psycopg.connect(dsn) as conn:
        cache: dict[int, list[ChunkRow]] = {}

        for case in dataset.cases:
            raw_case = next(
                item for item in raw["cases"] if item["question_id"] == case.question_id
            )

            for index, anchor in enumerate(case.expected_evidence):
                total += 1
                rows = cache.get(anchor.document_id)

                if rows is None:
                    rows = _fetch_rows(conn, anchor.document_id)
                    cache[anchor.document_id] = rows

                if not rows:
                    failures.append(
                        f"{case.question_id}: document {anchor.document_id} has no chunks"
                    )
                    continue

                try:
                    resolved = resolve_one(
                        document_id=anchor.document_id,
                        rows=rows,
                        anchor=anchor.anchor,
                        expected_page=anchor.page,
                    )
                except AnchorResolutionError as exc:
                    failures.append(f"{case.question_id}: {exc}")
                    continue

                raw_case["expected_evidence"][index]["page"] = resolved.page
                page_updates[(case.question_id, index)] = resolved.page or 0

                if not resolved.page_matches:
                    page_mismatches.append(
                        f"{case.question_id}: anchor page {resolved.expected_page} "
                        f"-> actual {resolved.page} (chunk {resolved.chunk_index})"
                    )

    print(f"cases            : {len(dataset.cases)}")
    print(f"anchors checked  : {total}")
    print(f"anchors failed   : {len(failures)}")
    print(f"page mismatches  : {len(page_mismatches)}")

    for item in page_mismatches:
        print(f"  [page] {item}")

    for item in failures:
        print(f"  [fail] {item}")

    if args.write_pages and total and not failures:
        Path(args.dataset).write_text(
            json.dumps(raw, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"pages written back to {args.dataset}")

    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
