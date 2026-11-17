"""合成 PDF 工程冒烟：真实数据库及 Worker，Mock Agent，不评价科研语义。"""

import argparse
import json
import os
import time
from pathlib import Path
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import make_url


class DemoError(RuntimeError):
    """允许向终端公开的演示校验错误，不包装底层含凭据的异常文本。"""


def require_test_database(db):
    """写入或清理前同时验证连接配置和服务器实际数据库身份。"""
    if make_url(db.get_bind().engine.url).database != "docurag_test":
        raise DemoError("Demo requires docurag_test")
    if db.scalar(text("select current_database()")) != "docurag_test":
        raise DemoError("Unexpected server database identity")


def synthetic_pdf(marker):
    """沿用现有测试的 PyMuPDF 合成方式，唯一标记避免命中其他文档。"""
    import fitz

    with fitz.open() as pdf:
        pdf.new_page().insert_text((72, 72), f"Synthetic spectrogram evidence {marker}")
        return pdf.tobytes()


def wait_for_task(client, task_id, timeout):
    """有限等待数据库任务终态；没有 Beat 时不掩盖重试等待。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get(f"/tasks/{task_id}")
        response.raise_for_status()
        state = response.json()
        if state["status"] == "completed":
            return state
        if state["status"] not in ("pending", "processing"):
            raise DemoError(f"Worker task failed: {state['status']}")
        time.sleep(0.1)
    raise TimeoutError(f"Worker task timeout: {task_id}")


def cleanup_owned(db, document_id, filename, storage):
    """只清理本次唯一文件名对应的文档；活跃任务不强删。"""
    from app.models.document import Document
    from app.services.document_deletion_service import DocumentDeletionService

    require_test_database(db)
    document = db.get(Document, document_id)
    if document is None:
        return
    if document.filename != filename:
        raise DemoError("Cleanup ownership mismatch")
    file_id = document.file_id
    if DocumentDeletionService(db).delete(document_id) != "deleted":
        raise DemoError(f"Cleanup deferred for active task; document_id={document_id}")
    cleanup_file_job(db, file_id, storage)


def cleanup_file_job(db, file_id, storage):
    """恢复已确认归属的单个文件任务，不扫描或领取其他文件的清理任务。"""
    from app.services.file_cleanup_repository import FileCleanupRepository

    require_test_database(db)
    # 不调用全局 cleanup_once，避免替其他文档执行清理任务。
    repository = FileCleanupRepository(db)
    job = repository.get_by_file_id(file_id)
    if job is None:
        raise DemoError("Cleanup job not found")
    if job.status == "completed":
        if storage.get_pdf_path(file_id) is not None:
            raise DemoError("Completed cleanup job still has a file")
        return
    attempt = repository.claim_cleanup_job(job.id)
    if attempt is None:
        raise DemoError("Cleanup job was concurrently claimed")
    db.commit()
    try:
        storage.delete_pdf(file_id)
    except Exception:
        repository.release_claimed_job(job.id, attempt)
        db.commit()
        print(json.dumps({"cleanup": "requires_recovery", "file_id": file_id}))
        raise
    if not repository.complete_claimed_job(job.id, attempt):
        raise DemoError("Cleanup lease was lost")
    db.commit()


def run_demo(client, session_factory, tool_session_factory, storage, timeout=30):
    """实际上传、检索、读取证据，最后清理自己的数据，不产生模型费用。"""
    from app.agent.llm_adapter import LLMResponse
    from app.agent.mock_llm import MockLLMAdapter
    from app.agent.paper_tools import build_paper_tool_registry
    from app.agent.research_agent import ResearchAgent
    from app.agent.tool_executor import ToolExecutor
    from app.agent.tool_schemas import ToolCall

    with session_factory() as db:
        require_test_database(db)
    marker = uuid4().hex
    filename = f"docurag-smoke-{marker}.pdf"
    document_id = None
    task_id = None
    pdf_bytes = synthetic_pdf(marker)
    try:
        response = client.post(
            "/papers/upload",
            files={"file": (filename, pdf_bytes, "application/pdf")},
        )
        response.raise_for_status()
        uploaded = response.json()
        document_id = uploaded["document_id"]
        task_id = uploaded["task_id"]
        if uploaded.get("dispatch_status") != "sent":
            raise DemoError("Worker dispatch deferred")
        wait_for_task(client, uploaded["task_id"], timeout)
        pages_response = client.get(f"/papers/{document_id}/pages")
        pages_response.raise_for_status()
        chunks_response = client.get(f"/papers/{document_id}/chunks")
        chunks_response.raise_for_status()
        search = client.post("/search", json={
            "query": marker,
            "mode": "literal",
            "document_id": document_id,
            "limit": 5,
        })
        search.raise_for_status()
        matches = search.json()
        if not matches:
            raise DemoError("PostgreSQL search returned no matches")
        hit = matches[0]
        pages = pages_response.json()
        chunks = chunks_response.json()
        source_chunk = next(
            (chunk for chunk in chunks if chunk["id"] == hit["chunk_id"]),
            None,
        )
        if (
            len(pages) != 1 or pages[0]["page_number"] != 1
            or marker not in pages[0]["content"]
            or source_chunk is None
            or source_chunk["content"] != hit["content"]
            or hit["content"] not in pages[0]["content"]
            or hit["document_id"] != document_id
            or hit["page_start"] != 1 or hit["page_end"] != 1
            or source_chunk["page_start"] != 1 or source_chunk["page_end"] != 1
        ):
            raise DemoError("Stored evidence does not match synthetic PDF")
        original = client.get(f"/papers/{document_id}/file")
        original.raise_for_status()
        if original.content != pdf_bytes:
            raise DemoError("Original PDF bytes mismatch")
        mock = MockLLMAdapter([
            LLMResponse(
                provider="mock", model="scripted", response_type="tool_calls",
                tool_calls=[ToolCall(
                    call_id="dynamic-evidence",
                    name="get_evidence",
                    arguments={"document_id": document_id, "chunk_id": hit["chunk_id"]},
                )],
            ),
            LLMResponse(
                provider="mock", model="scripted", response_type="final_answer",
                content="Synthetic engineering smoke only; no scientific quality claim.",
            ),
        ])
        result = ResearchAgent(
            llm=mock,
            executor=ToolExecutor(
                build_paper_tool_registry(tool_session_factory),
                max_calls=5, max_output_chars=10000,
            ),
            max_llm_calls=3,
        ).run(f"Read evidence in document {document_id}")
        if (
            result.status != "completed" or len(result.tool_results) != 1
            or result.tool_results[0].status != "success"
        ):
            raise DemoError("Mock Agent evidence tool failed")
        tool_message = next(
            message for message in mock.calls[1]["messages"]
            if message.role == "tool"
        )
        output = json.loads(tool_message.content)["output"]
        for key in ("document_id", "chunk_id", "page_start", "page_end", "content"):
            if output[key] != hit[key]:
                raise DemoError(f"Evidence mismatch: {key}")
        return {
            "passed": True, "validation": "synthetic_engineering",
            "provider": "mock", "document_id": document_id,
            "chunk_id": hit["chunk_id"], "task_id": task_id,
            "cleanup": "completed",
        }
    finally:
        if document_id is not None:
            try:
                with session_factory() as db:
                    cleanup_owned(db, document_id, filename, storage)
            except Exception as exc:
                # 只输出恢复定位信息，不输出数据库异常文本、凭据或模型内容。
                print(json.dumps({
                    "passed": False, "document_id": document_id,
                    "task_id": task_id, "filename": filename,
                    "cleanup_error_type": type(exc).__name__,
                    "cleanup": "requires_recovery",
                }))
                raise


def main():
    """导入应用前锁定测试环境，调用专用队列中的真实 Worker。"""
    from dotenv import dotenv_values

    parser = argparse.ArgumentParser()
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--queue", required=True, help="Dedicated smoke Worker queue")
    args = parser.parse_args()
    if args.timeout <= 0 or not args.queue.startswith("docurag-smoke-"):
        parser.error("Use positive timeout and a dedicated queue, not docurag")
    url = (
        os.environ.get("TEST_DATABASE_URL")
        or dotenv_values(".env.test").get("TEST_DATABASE_URL")
    )
    if not url or make_url(url).database != "docurag_test":
        parser.error("TEST_DATABASE_URL must target docurag_test")
    os.environ.update(
        DATABASE_URL=url, APP_ENV="test", AUTH_ENABLED="false",
        ENV_FILE=".env.test", LLM_PROVIDER="mock",
    )
    from fastapi.testclient import TestClient
    from app.main import app
    from app.db.session import SessionLocal
    from app.agent.tool_db import make_production_tool_session
    from app.core.config import get_settings
    from app.services.file_storage import LocalFileStorage
    from app.worker.celery_app import celery_app
    from app.worker.paper_tasks import process_paper_task

    with SessionLocal() as db:
        require_test_database(db)
    # 仅改变当前演示进程路由，不改变公共配置或开发队列。
    celery_app.conf.task_routes = {process_paper_task.name: {"queue": args.queue}}
    celery_app.conf.broker_connection_timeout = 3
    celery_app.conf.task_publish_retry = False
    replies = celery_app.control.inspect(timeout=2).active_queues() or {}
    if not any(queue["name"] == args.queue for queues in replies.values() for queue in queues):
        raise DemoError("No Worker consuming dedicated queue; no PDF uploaded")
    with TestClient(app) as client:
        summary = run_demo(
            client, SessionLocal,
            make_production_tool_session(statement_timeout_ms=3000),
            LocalFileStorage(Path(get_settings().UPLOAD_DIR)), args.timeout,
        )
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({
            "passed": False, "error_type": type(exc).__name__,
            "reason": str(exc) if isinstance(exc, DemoError) else None,
        }))
        raise SystemExit(1)
