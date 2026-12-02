from app.agent.evidence import collect_evidence
from app.agent.tool_executor import ToolExecutionResult, ToolExecutor
from app.agent.tool_registry import ToolRegistry, RegisteredTool
from app.agent.tool_schemas import SearchChunksArgs, ToolCall


def row(i, page=1, doc=1):
    return dict(document_id=doc, chunk_id=i, title='paper', page_start=page, page_end=page, content='text')


def result(rows, name='search_chunks'):
    return ToolExecutionResult(call_id='a', name=name, status='success', output=rows, elapsed_ms=0)


def test_collector_replaces_same_page_redundancy_with_new_document():
    items = [row(i) for i in range(1, 11)] + [row(11, doc=2)]
    selected = collect_evidence([result(items)])
    assert len(selected) == 10
    assert {x.document_id for x in selected} == {1, 2}


def test_collector_protects_exact_evidence_after_pool_full():
    selected = collect_evidence([result([row(i) for i in range(1, 11)]), result(row(11, page=2), 'get_evidence')])
    assert 11 in {x.chunk_id for x in selected}


def test_duplicate_search_preserves_live_read_and_charges_budget():
    calls = []
    registry = ToolRegistry()
    registry.register(RegisteredTool(name='search_chunks', description='test', args_model=SearchChunksArgs, handler=lambda args: calls.append(args.query) or []))
    executor = ToolExecutor(registry, max_calls=2)
    for call_id in ('a', 'b'):
        assert executor.execute(ToolCall(call_id=call_id, name='search_chunks', arguments={'query': 'alpha'})).status == 'success'
    assert calls == ['alpha', 'alpha']
    assert executor.call_count == 2


def test_implicit_literal_falls_back_once_but_explicit_literal_does_not():
    from app.agent.paper_tools import search_chunks_with_default_fallback
    class Service:
        def __init__(self): self.modes = []
        def search_chunks(self, query, *, mode, document_id, limit):
            self.modes.append(mode)
            return ['hit'] if mode == 'fts' else []
    service = Service()
    assert search_chunks_with_default_fallback(service, SearchChunksArgs(query='alpha')) == ['hit']
    assert service.modes == ['literal', 'fts']
    service = Service()
    assert search_chunks_with_default_fallback(service, SearchChunksArgs(query='alpha', mode='literal')) == []
    assert service.modes == ['literal']


def test_fallback_hit_and_explicit_modes_do_not_retry():
    from app.agent.paper_tools import search_chunks_with_default_fallback
    class Service:
        def __init__(self): self.modes = []
        def search_chunks(self, query, *, mode, document_id, limit):
            self.modes.append(mode)
            return [mode]
    for args, expected in [(SearchChunksArgs(query='x'), 'literal'), (SearchChunksArgs(query='x', mode='fts'), 'fts')]:
        service = Service()
        assert search_chunks_with_default_fallback(service, args) == [expected]
        assert service.modes == [expected]


def test_fallback_empty_and_error_are_bounded():
    import pytest
    from app.agent.paper_tools import search_chunks_with_default_fallback
    class Service:
        def __init__(self, fail): self.modes, self.fail = [], fail
        def search_chunks(self, query, *, mode, document_id, limit):
            self.modes.append(mode)
            if mode == 'fts' and self.fail: raise RuntimeError('controlled')
            return []
    service = Service(False)
    assert search_chunks_with_default_fallback(service, SearchChunksArgs(query='x')) == []
    assert service.modes == ['literal', 'fts']
    service = Service(True)
    with pytest.raises(RuntimeError): search_chunks_with_default_fallback(service, SearchChunksArgs(query='x'))
    assert service.modes == ['literal', 'fts']


def test_fallback_trace_records_real_sql_without_changing_result(db_session):
    from app.agent.paper_tools import search_chunks_with_default_fallback
    from app.evaluation.agent_quality.retrieval_trace import TraceCollector, trace_context
    from app.services.search_service import SearchService
    args = SearchChunksArgs(query='unlikely_missing_term_817263')
    plain = search_chunks_with_default_fallback(SearchService(db_session), args)
    collector = TraceCollector(enabled=True)
    with trace_context(collector, 'run', 'case', 'call'):
        traced = search_chunks_with_default_fallback(SearchService(db_session), args)
    assert traced == plain == []
    event, = collector.records()
    assert event.fallback and event.fallback_reason == 'implicit_literal_empty'
    assert event.extra_sql_count == 1 and event.result_count == 0
    assert event.tool_call_id == 'call' and event.query is None


def test_fallback_fts_hit_real_postgres_and_trace(db_session):
    from app.agent.paper_tools import search_chunks_with_default_fallback
    from app.evaluation.agent_quality.retrieval_trace import TraceCollector, trace_context
    from app.models.document import Chunk, Document
    from app.services.search_service import SearchService
    document = Document(title='p11 controlled fixture', filename='p11.txt', parse_status='parsed')
    db_session.add(document); db_session.flush()
    chunk = Chunk(document_id=document.id, chunk_index=0, page_start=1, page_end=1, content='alpha intervening beta')
    db_session.add(chunk); db_session.flush()
    args = SearchChunksArgs(query='alpha beta', document_id=document.id)
    collector = TraceCollector(enabled=True)
    with trace_context(collector, 'r', 'c', 't'):
        found = search_chunks_with_default_fallback(SearchService(db_session), args)
    assert [x.chunk_id for x in found] == [chunk.id]
    event, = collector.records()
    assert event.extra_sql_count == 2 and event.returned_chunk_ids == (chunk.id,)
