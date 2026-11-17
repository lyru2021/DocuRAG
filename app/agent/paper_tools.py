"""将科研 Agent 的白名单工具绑定到真实 PostgreSQL 检索服务。"""
import json
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent.tool_registry import RegisteredTool, ToolRegistry
from app.agent.tool_schemas import (
    GetEvidenceArgs,
    SearchChunksArgs,
    SearchPapersArgs,
)
from app.core.request_logging import request_id_context
from app.models.document import Chunk, Document
from app.schemas.search import SearchResult
from app.services.retrieval_transaction import run_with_savepoint
from app.services.retrievers import KeywordRetriever
from app.services.search_orchestrator import SearchOrchestrator
from app.services.search_router import SearchRequest
from app.services.search_service import SearchService


logger = logging.getLogger("docurag.agent.retrieval")


class EvidenceNotFoundError(LookupError):
    """请求的证据不存在，或不属于指定的已解析论文。"""


class HybridRetrievalError(RuntimeError):
    """两路检索器全部失败，无法返回任何可用证据。"""


def get_evidence(
    db: Session,
    args: GetEvidenceArgs,
) -> SearchResult:
    """按真实数据库 ID 读取已解析论文的指定 Chunk。"""

    row = db.execute(
        select(Chunk, Document)
        .join(Document, Chunk.document_id == Document.id)
        .where(
            Chunk.id == args.chunk_id,
            Chunk.document_id == args.document_id,
            Document.parse_status == "parsed",
        )
    ).one_or_none()

    if row is None:
        raise EvidenceNotFoundError(
            "evidence not found for the specified document and chunk"
        )

    chunk, document = row

    return SearchResult(
        document_id=document.id,
        title=document.title,
        chunk_id=chunk.id,
        page_start=chunk.page_start,
        page_end=chunk.page_end,
        content=chunk.content,
        score=None,
        retrieval_source="postgres_literal",
    )


def search_chunks_hybrid(
    db: Session,
    service: SearchService,
    args: SearchChunksArgs,
) -> list[SearchResult]:
    """用 RRF 融合 literal 与 FTS 两路结果，输出与单路检索一致。

    装配方式与 `/search/orchestrated` 完全一致（同一个 `SearchOrchestrator`、
    同一个 `strategy="hybrid"`），不在这里复制 RRF 实现，避免两份排序逻辑漂移。
    输出仍是 `list[SearchResult]`——`collect_evidence()` 只认这个形状，
    换成带 `degraded` 字段的 dict 会让全部证据被静默丢弃。
    """

    orchestrator = SearchOrchestrator(
        {
            "keyword_literal": KeywordRetriever(
                service,
                mode="literal",
            ),
            "keyword_fts": KeywordRetriever(
                service,
                mode="fts",
            ),
        },
        # 单路失败只回滚该路的 SAVEPOINT。否则 PostgreSQL 会把整个事务
        # 标记为 aborted，另一路也查不了，降级就无从谈起。
        retrieval_runner=lambda operation: run_with_savepoint(
            db,
            operation,
        ),
    )

    response = orchestrator.execute(
        SearchRequest(
            query=args.query,
            document_id=args.document_id,
            strategy="hybrid",
            limit=args.limit,
        )
    )

    failed = [
        log_entry.retriever
        for log_entry in response.execution_log
        if log_entry.status != "success"
    ]

    succeeded = any(
        log_entry.status == "success"
        for log_entry in response.execution_log
    )

    # 只记录检索元数据，不记录查询词或正文（与工具执行日志的约定一致）。
    logger.info(
        json.dumps(
            {
                "event": "agent_hybrid_retrieval",
                "request_id": request_id_context.get(),
                "document_id": args.document_id,
                "limit": args.limit,
                "fusion_method": response.fusion_method,
                "result_count": len(response.results),
                "degraded": bool(failed),
                "failed_retrievers": failed,
            },
            ensure_ascii=False,
        )
    )

    if not succeeded:
        raise HybridRetrievalError(
            "all hybrid retrievers failed: "
            + ", ".join(failed)
        )

    return response.results


def build_paper_tool_registry(
    session_factory: Callable[[], AbstractContextManager[Session]],
) -> ToolRegistry:
    """让每次工具执行在独立、受控的数据库上下文中完成。"""

    registry = ToolRegistry()
    
    #主要工具的handler函数，访问数据库
    def search_papers_handler(args: SearchPapersArgs):
        """在短事务内查询论文元数据。"""

        with session_factory() as db:
            service = SearchService(db)

            return service.search_papers(
                document_id=args.document_id,
                title=args.title,
                doi=args.doi,
                author=args.author,
                year=args.year,
                limit=args.limit,
            )

    def search_chunks_handler(args: SearchChunksArgs):
        """在短事务内检索已解析论文的正文。"""

        with session_factory() as db:
            service = SearchService(db)

            # hybrid 在内部并行调用两个 Retriever，但对模型仍只是 1 次工具调用。
            if args.mode == "hybrid":
                return search_chunks_hybrid(db, service, args)

            return service.search_chunks(
                args.query,
                mode=args.mode,
                document_id=args.document_id,
                limit=args.limit,
            )

    def get_evidence_handler(args: GetEvidenceArgs):
        """在短事务内精确读取数据库中的 Chunk。"""

        with session_factory() as db:
            return get_evidence(db, args)
    
    #主要的三个工具
    registry.register(
        RegisteredTool(
            name="search_papers",
            description=(
                "Search stored academic papers by document ID, "
                "title, DOI, author, or publication year."
            ),
            args_model=SearchPapersArgs,
            handler=search_papers_handler,
        )
    )

    registry.register(
        RegisteredTool(
            name="search_chunks",
            description=(
                "Search parsed paper text using literal matching, "
                "PostgreSQL full-text search, or RRF-fused hybrid. "
                "Use hybrid when a literal phrase returns nothing."
            ),
            args_model=SearchChunksArgs,
            handler=search_chunks_handler,
        )
    )

    registry.register(
        RegisteredTool(
            name="get_evidence",
            description=(
                "Retrieve exact stored evidence using "
                "document_id and chunk_id."
            ),
            args_model=GetEvidenceArgs,
            handler=get_evidence_handler,
        )
    )

    return registry