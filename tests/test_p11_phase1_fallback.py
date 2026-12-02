"""Non-paid paired fallback checks; docurag_test only through db_session."""
from contextlib import nullcontext
from unittest.mock import patch

import pytest
from sqlalchemy import event

from app.agent.llm_adapter import LLMResponse, LLMUsage
from app.agent.mock_llm import MockLLMAdapter
from app.agent.paper_tools import build_paper_tool_registry
from app.agent.research_agent import ResearchAgent
from app.agent.tool_executor import ToolExecutor
from app.agent.tool_schemas import SearchChunksArgs, ToolCall
from app.agent.evidence import collect_evidence
from app.evaluation.agent_quality.retrieval_trace import TraceCollector, trace_context
from app.models.document import Chunk, Document
import app.agent.paper_tools as paper


def old_literal(service,args):
    """A: reproduce HEAD handler's single search; shared current code otherwise."""
    return service.search_chunks(args.query,mode=args.mode,document_id=args.document_id,limit=args.limit)


def test_mock_agent_single_variable_fallback(db_session):
    doc=Document(title='phase1 controlled',filename='phase1.txt',parse_status='parsed')
    db_session.add(doc);db_session.flush()
    doc_id=doc.id
    chunk=Chunk(document_id=doc_id,chunk_index=0,content='alpha intervening gamma',page_start=1,page_end=1)
    db_session.add(chunk);db_session.flush();chunk_id=chunk.id
    request=ToolCall(call_id='search-1',name='search_chunks',arguments={'query':'gamma alpha','document_id':doc_id})
    def run(control):
        response=[LLMResponse(response_type='tool_calls',tool_calls=[request],provider='mock',model='mock',usage=LLMUsage(total_tokens=4)), LLMResponse(response_type='final_answer',content='fixed answer',provider='mock',model='mock',usage=LLMUsage(total_tokens=3))]
        trace=TraceCollector(enabled=True); executor=ToolExecutor(build_paper_tool_registry(lambda:nullcontext(db_session)),max_calls=10)
        agent=ResearchAgent(MockLLMAdapter(response),executor,max_llm_calls=8,max_total_tokens=60000)
        calls=[];conn=db_session.connection()
        def before(conn,cursor,statement,parameters,context,executemany):calls.append(statement)
        event.listen(conn,'before_cursor_execute',before)
        try:
            with patch.object(paper,'search_chunks_with_default_fallback',old_literal) if control else nullcontext():
                with trace_context(trace,'phase1-mock','case',''):
                    result=agent.run('fixed test question'); evidence=collect_evidence(result.tool_results)
        finally:event.remove(conn,'before_cursor_execute',before)
        return result,evidence,trace,len(calls)
    a,ea,ta,qa=run(True);b,eb,tb,qb=run(False)
    assert (a.status,a.answer,a.tool_calls,a.llm_calls,a.total_tokens)==(b.status,b.answer,b.tool_calls,b.llm_calls,b.total_tokens)==('completed','fixed answer',1,2,7)
    assert ea==[] and [x.chunk_id for x in eb]==[chunk_id]
    assert qa==1 and qb==3
    fallback=[x for x in tb.records() if x.event=='fallback']
    assert len(fallback)==1 and fallback[0].extra_sql_count==2 and fallback[0].elapsed_ms>=0 and fallback[0].tool_call_id=='search-1'
    assert any(x.tool_call_id=='search-1' and x.chunk_id==chunk_id and x.retrieval_mode=='fts' and x.fallback_reason=='implicit_literal_empty' for x in tb.candidate_records())
    assert not [x for x in ta.records() if x.event=='fallback']
    print(f'phase1 control_sql={qa} treatment_sql={qb} extra_sql={fallback[0].extra_sql_count} fallback_ms={fallback[0].elapsed_ms:.3f} tool_calls={b.tool_calls}')


@pytest.mark.parametrize('mode', ['literal','fts'])
def test_explicit_mode_is_never_retried(mode):
    class Service:
        def __init__(self):self.calls=[]
        def search_chunks(self,query,*,mode,document_id,limit):self.calls.append(mode);return []
    service=Service()
    assert paper.search_chunks_with_default_fallback(service,SearchChunksArgs(query='terms',mode=mode))==[]
    assert service.calls==[mode]


def test_default_retry_is_bounded_even_when_empty():
    class Service:
        def __init__(self):self.calls=[]
        def search_chunks(self,query,*,mode,document_id,limit):self.calls.append(mode);return []
    service=Service()
    assert paper.search_chunks_with_default_fallback(service,SearchChunksArgs(query='terms'))==[]
    assert service.calls==['literal','fts']


def test_or_disabled_and_budget_remains_enforced():
    import inspect
    from app.services.chunk_search_repository import ChunkSearchRepository
    from app.agent.tool_registry import RegisteredTool, ToolRegistry
    assert inspect.signature(ChunkSearchRepository.__init__).parameters['fts_or_enabled'].default is False
    registry=ToolRegistry(); registry.register(RegisteredTool(name='search_chunks',description='test',args_model=SearchChunksArgs,handler=lambda args: []))
    executor=ToolExecutor(registry,max_calls=1)
    assert executor.execute(ToolCall(call_id='1',name='search_chunks',arguments={'query':'term'})).status=='success'
    assert executor.execute(ToolCall(call_id='2',name='search_chunks',arguments={'query':'term'})).status=='limit_exceeded'
    assert executor.call_count==1


def test_explicit_hybrid_does_not_use_implicit_fallback(monkeypatch):
    def forbid(*a,**kw):raise AssertionError('fallback must not run')
    monkeypatch.setattr(paper,'search_chunks_with_default_fallback',forbid)
    monkeypatch.setattr(paper,'search_chunks_hybrid',lambda db,service,args: [])
    registry=build_paper_tool_registry(lambda:nullcontext(None))
    out=ToolExecutor(registry,max_calls=10).execute(ToolCall(call_id='h',name='search_chunks',arguments={'query':'terms','mode':'hybrid'}))
    assert out.status=='success' and out.output==[]
