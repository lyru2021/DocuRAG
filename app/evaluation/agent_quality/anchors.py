"""把「文本锚点」解析成具体 chunk——唯一碰数据库的模块。

三条硬规则：

1. **精确子串匹配**（``strpos``），不做模糊匹配、不做空白归一化。PDF 抽取
   会产生换行和双空格，一旦允许归一化，锚点就会慢慢退化成"关键词搜索"，
   检索召回率随之虚高。
2. **同一文档内命中多个 chunk 即报错**。锚点落在两个 chunk 的边界上，
   说明它不是一段可定位的证据，说明"预期证据范围"本身有歧义。
3. **页码不一致不阻断**，只标记并进入报告的「页码对应准确性」。页码来自
   篇幅映射，chunk 跨页时起点页码与锚点所在页天然可能差一页；把它做成
   致命错误会让整批解析卡在无意义的边界情况上。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable, Sequence

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.evaluation.agent_quality.dataset import normalize_anchor_text
from app.evaluation.agent_quality.schema import EvidenceAnchor


class AnchorResolutionError(ValueError):
    """锚点无法唯一解析。"""


@dataclass(frozen=True)
class ChunkRow:
    chunk_id: int
    chunk_index: int
    page: int | None
    content: str


@dataclass(frozen=True)
class ResolvedAnchor:
    document_id: int
    chunk_id: int
    chunk_index: int
    page: int | None
    expected_page: int | None
    anchor: str

    @property
    def page_matches(self) -> bool:
        # 没标注页码时不参与比较，返回 True 表示"无可比对"。
        if self.expected_page is None or self.page is None:
            return True

        return self.page == self.expected_page


def find_matching_rows(rows: Sequence[ChunkRow], anchor: str) -> list[ChunkRow]:
    """纯函数：在给定 chunk 里找包含锚点的那些。"""

    return [row for row in rows if anchor in row.content]


def resolve_one(
    document_id: int,
    rows: Sequence[ChunkRow],
    anchor: str,
    expected_page: int | None = None,
) -> ResolvedAnchor:
    """解析单个锚点。0 命中或多命中都抛错，错误信息要能直接指导修题。"""

    hits = find_matching_rows(rows, anchor)

    if not hits:
        # 诊断：如果只是空白差异，明确说出来，否则很容易误以为锚点写错字。
        normalized = normalize_anchor_text(anchor)
        loose = [
            row.chunk_index
            for row in rows
            if normalized and normalized in normalize_anchor_text(row.content)
        ]

        hint = (
            f" (found in chunk {loose} after whitespace normalization — "
            "anchor differs only in line breaks/spaces; copy the exact text)"
            if loose
            else ""
        )

        raise AnchorResolutionError(
            f"anchor not found in document {document_id}: {anchor!r}{hint}"
        )

    if len(hits) > 1:
        raise AnchorResolutionError(
            f"anchor is ambiguous in document {document_id}: {anchor!r} "
            f"matches chunks {[row.chunk_index for row in hits]}"
        )

    hit = hits[0]

    return ResolvedAnchor(
        document_id=document_id,
        chunk_id=hit.chunk_id,
        chunk_index=hit.chunk_index,
        page=hit.page,
        expected_page=expected_page,
        anchor=anchor,
    )


RowFetcher = Callable[[int], Sequence[ChunkRow]]


def iter_resolved(anchors: Iterable[EvidenceAnchor], fetch: RowFetcher):
    """逐个解析，缓存同一文档的 chunk 列表，避免一道题取两次库。"""

    cache: dict[int, Sequence[ChunkRow]] = {}

    for item in anchors:
        rows = cache.get(item.document_id)

        if rows is None:
            rows = fetch(item.document_id)
            cache[item.document_id] = rows

        yield resolve_one(
            document_id=item.document_id,
            rows=rows,
            anchor=item.anchor,
            expected_page=item.page,
        )


def fetch_document_chunks(session: Session) -> RowFetcher:
    """构造从 PostgreSQL 取 chunk 的 fetcher（按 chunk_index 排序，结果稳定）。"""

    def fetch(document_id: int) -> list[ChunkRow]:
        rows = session.execute(
            text(
                """
                select id, chunk_index, page_start, content
                from chunks
                where document_id = :document_id
                order by chunk_index
                """
            ),
            {"document_id": document_id},
        ).all()

        return [
            ChunkRow(
                chunk_id=row[0],
                chunk_index=row[1],
                page=row[2],
                content=row[3],
            )
            for row in rows
        ]

    return fetch
