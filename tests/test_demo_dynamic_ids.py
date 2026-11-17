"""验证演示的数据归属、动态标识和真实语料消歧。"""

import pytest
from contextlib import nullcontext
from sqlalchemy import select, func

from app.models.document import Document
from evaluation.demo.run_agent_tool_demo import cleanup_file_job, cleanup_owned, require_test_database, run_demo, wait_for_task
from scripts.evaluate_day12_real import check_documents, make_questions


def test_database_identity(db_session):
    require_test_database(db_session)


@pytest.mark.parametrize("status", ["failed", "retry_pending"])
def test_worker_failure_is_explicit(status):
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"status": status}

    class Client:
        def get(self, path):
            return Response()

    with pytest.raises(RuntimeError, match="Worker"):
        wait_for_task(Client(), "generated-task", timeout=0.1)


def test_missing_corpus(db_session):
    with pytest.raises(RuntimeError, match="exactly one"):
        check_documents(["missing-a.pdf", "missing-b.pdf"], db_session)


def test_duplicate_corpus(db_session):
    for _ in range(2):
        db_session.add(Document(title="duplicate", filename="duplicate.pdf", parse_status="parsed"))
    db_session.flush()
    with pytest.raises(RuntimeError, match="exactly one"):
        check_documents(["duplicate.pdf", "other.pdf"], db_session)


def test_questions_use_resolved_ids(db_session):
    for name in ("paper-a.pdf", "paper-b.pdf"):
        db_session.add(Document(title=name, filename=name, parse_status="parsed"))
    db_session.flush()
    documents = check_documents(["paper-a.pdf", "paper-b.pdf"], db_session)
    ids = list(documents)
    assert len(ids) == 2 and ids[0] != ids[1]
    assert f"document {ids[0]} and document {ids[1]}" in make_questions(documents)[0]


@pytest.fixture
def demo_runtime(client, db_session, monkeypatch, tmp_path):
    """实际 API 与 PostgreSQL，派发替身同步执行处理服务，不冒充真实 Worker。"""
    from app.core.config import get_settings
    from app.agent.tool_db import make_test_tool_session
    from app.services.file_storage import LocalFileStorage
    from app.services.paper_processing_service import PaperProcessingService
    from app.models.processing_job import ProcessingJob
    from app.worker.paper_tasks import process_paper_task

    monkeypatch.setattr(get_settings(), "UPLOAD_DIR", str(tmp_path))
    storage = LocalFileStorage(tmp_path)

    def dispatch(args, **kwargs):
        job = db_session.scalar(select(ProcessingJob).where(ProcessingJob.task_id == args[0]))
        document = db_session.get(Document, job.document_id)
        data = storage.get_pdf_path(document.file_id).read_bytes()
        PaperProcessingService(db_session).process_pdf(document.id, data)
        job.status = "completed"
        db_session.commit()

    monkeypatch.setattr(process_paper_task, "apply_async", dispatch)
    return client, lambda: nullcontext(db_session), make_test_tool_session(db_session), storage


@pytest.mark.parametrize("existing", [False, True])
def test_repeated_demo_preserves_other_documents(demo_runtime, db_session, existing):
    before = db_session.scalar(select(func.count()).select_from(Document))
    if existing:
        sentinel = Document(title="Keep me", filename="keep-me.pdf")
        db_session.add(sentinel)
        db_session.flush()
        before += 1
    first = run_demo(*demo_runtime)
    second = run_demo(*demo_runtime)
    assert first["passed"] and second["passed"]
    assert first["document_id"] != second["document_id"]
    assert first["chunk_id"] != second["chunk_id"]
    assert second["document_id"] > 1
    assert db_session.scalar(select(func.count()).select_from(Document)) == before
    assert not list(demo_runtime[3].storage_dir.glob("*.pdf"))
    if existing:
        assert db_session.get(Document, sentinel.id).title == "Keep me"


def test_empty_search_fails_and_cleans(demo_runtime, monkeypatch):
    from app.services.search_service import SearchService
    monkeypatch.setattr(SearchService, "search_chunks", lambda *args, **kwargs: [])
    with pytest.raises(RuntimeError, match="no matches"):
        run_demo(*demo_runtime)
    assert not list(demo_runtime[3].storage_dir.glob("*.pdf"))


def test_cleanup_exception_is_not_success(demo_runtime, monkeypatch, db_session):
    from app.models.file_cleanup_job import FileCleanupJob
    def fail(file_id):
        raise OSError("simulated storage failure")
    original_delete = demo_runtime[3].delete_pdf
    monkeypatch.setattr(demo_runtime[3], "delete_pdf", fail)
    with pytest.raises(OSError, match="storage failure"):
        run_demo(*demo_runtime)
    jobs = list(db_session.scalars(select(FileCleanupJob).where(FileCleanupJob.status == "pending")))
    owned_jobs = [job for job in jobs if demo_runtime[3].get_pdf_path(job.file_id)]
    assert len(owned_jobs) == 1
    monkeypatch.setattr(demo_runtime[3], "delete_pdf", original_delete)
    cleanup_file_job(db_session, owned_jobs[0].file_id, demo_runtime[3])
    assert owned_jobs[0].status == "completed"
    assert demo_runtime[3].get_pdf_path(owned_jobs[0].file_id) is None


def test_cleanup_cannot_delete_unowned_document(db_session, sample_document, tmp_path):
    from app.services.file_storage import LocalFileStorage
    with pytest.raises(RuntimeError, match="ownership"):
        cleanup_owned(db_session, sample_document.id, "someone-else.pdf", LocalFileStorage(tmp_path))
    assert db_session.get(Document, sample_document.id) is not None


def test_invalid_database_is_rejected():
    class FakeEngine:
        url = "postgresql+psycopg://localhost/development"
        engine = None
    engine = FakeEngine()
    engine.engine = engine
    class FakeDB:
        def get_bind(self):
            return engine
        def scalar(self, statement):
            pytest.fail("Must reject development URL before connecting")
    with pytest.raises(RuntimeError, match="docurag_test"):
        require_test_database(FakeDB())


def test_unparsed_corpus_is_rejected(db_session):
    db_session.add(Document(title="Pending", filename="pending-corpus.pdf", parse_status="pending"))
    db_session.flush()
    with pytest.raises(RuntimeError, match="not parsed"):
        check_documents(["pending-corpus.pdf", "other.pdf"], db_session)


def test_actual_failed_task_state_cleans_document(demo_runtime, db_session, monkeypatch):
    from app.models.processing_job import ProcessingJob
    from app.worker.paper_tasks import process_paper_task
    def fail(args, **kwargs):
        job = db_session.scalar(select(ProcessingJob).where(ProcessingJob.task_id == args[0]))
        job.status = "failed"
        db_session.commit()
    monkeypatch.setattr(process_paper_task, "apply_async", fail)
    before = db_session.scalar(select(func.count()).select_from(Document))
    with pytest.raises(RuntimeError, match="Worker task failed"):
        run_demo(*demo_runtime)
    assert db_session.scalar(select(func.count()).select_from(Document)) == before
    assert not list(demo_runtime[3].storage_dir.glob("*.pdf"))


def test_pages_must_match_original(demo_runtime, monkeypatch):
    client = demo_runtime[0]
    original_get = client.get
    def corrupt_page(path, **kwargs):
        response = original_get(path, **kwargs)
        if path.endswith("/pages"):
            import httpx
            return httpx.Response(200, json=[{"page_number": 1, "content": "wrong source"}], request=response.request)
        return response
    monkeypatch.setattr(client, "get", corrupt_page)
    with pytest.raises(RuntimeError, match="Stored evidence"):
        run_demo(*demo_runtime)


def test_task_timeout_is_bounded():
    class Response:
        def raise_for_status(self):
            pass
        def json(self):
            return {"status": "pending"}
    class Client:
        def get(self, path):
            return Response()
    with pytest.raises(TimeoutError, match="timeout"):
        wait_for_task(Client(), "pending-task", timeout=0.001)


def test_server_identity_mismatch(db_session, monkeypatch):
    monkeypatch.setattr(db_session, "scalar", lambda statement: "production")
    with pytest.raises(RuntimeError, match="server database"):
        require_test_database(db_session)


def test_history_output_is_not_overwritten(tmp_path, monkeypatch):
    import scripts.evaluate_day12_real as evaluation
    marker = tmp_path / "overview.json"
    marker.write_text("historical result", encoding="utf-8")
    monkeypatch.setattr(evaluation, "check_documents", lambda filenames: {99: {}, 108: {}})
    monkeypatch.setattr("sys.argv", ["evaluate", "--papers", "a.pdf", "b.pdf", "--enable-paid-call", "--output-dir", str(tmp_path)])
    monkeypatch.setattr(evaluation, "make_graph", lambda: pytest.fail("No model call before output validation"))
    with pytest.raises(FileExistsError):
        evaluation.main()
    assert marker.read_text(encoding="utf-8") == "historical result"
