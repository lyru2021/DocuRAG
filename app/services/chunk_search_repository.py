"""使用 PostgreSQL 全文索引及原文匹配检索论文 Chunk。"""

from dataclasses import dataclass

from sqlalchemy import Float, cast, func, select
from sqlalchemy.orm import Session

from app.models.document import Chunk, Document
from app.services.fts_query import build_or_tsquery


@dataclass(frozen=True)
class ChunkSearchHit:
    """保留真实证据位置与检索来源的 Chunk 命中结果。"""

    document_id: int
    chunk_id: int
    page_start: int | None
    page_end: int | None
    content: str
    score: float
    retrieval_source: str


class ChunkSearchRepository:
    """封装英文全文检索与原文关键词匹配。"""

    def __init__(self, db: Session, *, fts_or_enabled: bool = False):
        """``fts_or_enabled`` 默认关闭。

        B-2 实验开关：关闭时 FTS 分支逐字使用原有
        ``websearch_to_tsquery``（AND 语义），行为与改动前完全一致；
        开启时改用 ``app.services.fts_query.build_or_tsquery`` 构造的
        OR tsquery。空 / 无效查询安全退化回 AND，绝不放大为全表。
        无论开关状态，``@@`` 左侧 ``to_tsvector('simple', content)``
        表达式不变，GIN 表达式索引仍可用；literal 分支不受影响。
        """
        self.db = db
        self.fts_or_enabled = bool(fts_or_enabled)

    def search(
        self,
        query: str,
        *,
        mode: str = "literal",
        document_id: int | None = None,
        limit: int = 20,
    ) -> list[ChunkSearchHit]:
        """按指定检索模式查询已解析文档的 Chunk。"""

        query = query.strip()

        if not query:
            raise ValueError("query must not be empty")

        if mode not in {"literal", "fts"}:
            raise ValueError("unsupported search mode")

        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")

        statement = (
            select(Chunk)
            .join(Document, Document.id == Chunk.document_id)
            .where(Document.parse_status == "parsed")
        )

        if document_id is not None:
            statement = statement.where(
                Chunk.document_id == document_id
            )

        if mode == "fts":
            vector = func.to_tsvector(
                "simple",
                Chunk.content,
            )
            if self.fts_or_enabled:
                # B-2 实验：仅把 AND 布尔关系换成 OR。tsquery 文本由纯函数
                # 构造（词项白名单 + 参数绑定），无效查询安全退化回原 AND。
                plan = build_or_tsquery(query)
                if plan.valid:
                    tsquery = func.to_tsquery("simple", plan.tsquery_argument)
                else:
                    tsquery = func.websearch_to_tsquery("simple", query)
            else:
                tsquery = func.websearch_to_tsquery(
                    "simple",
                    query,
                )
            score = func.ts_rank(vector, tsquery)

            statement = (
                statement
                .where(vector.op("@@")(tsquery))
                .add_columns(score.label("score"))
                .order_by(
                    score.desc(),
                    Chunk.document_id.asc(),
                    Chunk.chunk_index.asc(),
                    Chunk.id.asc(),
                )
            )

        else:
            escaped = (
                query.replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            )

            statement = (
                statement
                .where(
                    Chunk.content.ilike(
                        f"%{escaped}%",
                        escape="\\",
                    )
                )
                .add_columns(
                    cast(1.0, Float).label("score")
                )
                .order_by(
                    Chunk.document_id.asc(),
                    Chunk.chunk_index.asc(),
                    Chunk.id.asc(),
                )
            )

        statement = statement.limit(limit)

        return [
            ChunkSearchHit(
                document_id=chunk.document_id,
                chunk_id=chunk.id,
                page_start=chunk.page_start,
                page_end=chunk.page_end,
                content=chunk.content,
                score=float(score_value),
                retrieval_source=(
                    "postgres_fts"
                    if mode == "fts"
                    else "postgres_literal"
                ),
            )
            for chunk, score_value in self.db.execute(statement)
        ]