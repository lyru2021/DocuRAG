from app.evaluation.agent_quality.retrieval_trace import TraceCollector, trace_context
from app.agent.evidence import collect_evidence
from app.agent.tool_executor import ToolExecutionResult
from app.agent.tool_schemas import ToolCall


def candidate(i, source='postgres_literal', score=1.0):
    return {'document_id':1,'chunk_id':i,'page_start':1,'page_end':1,'title':'p','content':'secret','score':score,'retrieval_source':source}


def test_candidate_events_are_scoped_per_call_and_preserve_rank_and_score():
    trace=TraceCollector(enabled=True)
    with trace_context(trace,'run','case',''):
        for callid, rows in [('a',[candidate(1),candidate(2)]),('b',[candidate(1,'postgres_fts',0.5)])]:
            call=ToolCall(call_id=callid,name='search_chunks',arguments={'query':'private','mode':'literal' if callid=='a' else 'fts'})
            result=ToolExecutionResult(call_id=callid,name='search_chunks',status='success',output=rows,elapsed_ms=0)
            trace.sink.on_tool(call,result)
    events=trace.candidate_records()
    assert [(e.tool_call_id,e.rank_within_query) for e in events]==[('a',1),('a',2),('b',1)]
    assert events[0].score_type=='literal_constant' and events[2].score_type=='fts_rank'
    assert 'private' not in str(events) and 'secret' not in str(events)


def test_selection_trace_is_optional_and_preserves_output():
    rows=[candidate(i) for i in range(1,13)]
    result=ToolExecutionResult(call_id='a',name='search_chunks',status='success',output=rows,elapsed_ms=0)
    expected=collect_evidence([result])
    trace=TraceCollector(enabled=True)
    with trace_context(trace,'run','case',''):
        actual=collect_evidence([result])
    assert actual==expected
    actions=trace.candidate_records()
    assert len(actions)==12 and sum(e.candidate_action=='admitted' for e in actions)==10
    assert sum(e.candidate_action=='rejected' for e in actions)==2


def test_duplicate_sources_and_exact_override_are_recorded():
    trace=TraceCollector(enabled=True)
    first=ToolExecutionResult(call_id='a',name='search_chunks',status='success',output=[candidate(1)],elapsed_ms=0)
    second=ToolExecutionResult(call_id='b',name='search_chunks',status='success',output=[candidate(1)],elapsed_ms=0)
    exact=ToolExecutionResult(call_id='c',name='get_evidence',status='success',output=candidate(1),elapsed_ms=0)
    with trace_context(trace,'r','c',''):
        collect_evidence([first,second,exact])
    events=trace.candidate_records()
    assert [x.tool_call_id for x in events]==['a','b','c']
    assert [x.candidate_action for x in events]==['replaced','deduplicated','exact_read_override']


def test_disabled_and_broken_trace_do_not_change_result():
    from unittest.mock import patch
    result=ToolExecutionResult(call_id='a',name='search_chunks',status='success',output=[candidate(1)],elapsed_ms=0)
    expected=collect_evidence([result])
    disabled=TraceCollector()
    with trace_context(disabled,'r','c',''):
        assert collect_evidence([result])==expected
    assert not disabled.candidate_records()
    trace=TraceCollector(enabled=True)
    with trace_context(trace,'r','c',''), patch.object(trace.sink,'on_selection',side_effect=RuntimeError):
        assert collect_evidence([result])==expected


def test_missing_score_is_unknown_not_fabricated():
    trace=TraceCollector(enabled=True); row=candidate(1); row.pop('score'); row.pop('retrieval_source')
    call=ToolCall(call_id='a',name='search_chunks',arguments={'query':'q'})
    result=ToolExecutionResult(call_id='a',name='search_chunks',status='success',output=[row],elapsed_ms=0)
    with trace_context(trace,'r','c',''): trace.sink.on_tool(call,result)
    event,=trace.candidate_records()
    assert event.raw_score is None and event.score_type is None and event.retrieval_source is None


def test_contexts_are_isolated_concurrently():
    import asyncio
    async def task(name):
        trace=TraceCollector(enabled=True)
        with trace_context(trace,'run',name,''):
            await asyncio.sleep(0)
            call=ToolCall(call_id=name,name='search_chunks',arguments={'query':'q'})
            result=ToolExecutionResult(call_id=name,name='search_chunks',status='success',output=[candidate(1)],elapsed_ms=0)
            trace.sink.on_tool(call,result)
        return trace.candidate_records()
    async def run(): return await asyncio.gather(task('one'),task('two'))
    a,b=asyncio.run(run())
    assert [x.case_id for x in a]==['one'] and [x.case_id for x in b]==['two']


def test_fallback_and_hybrid_scores_are_not_mislabelled():
    from app.evaluation.agent_quality.retrieval_trace import RetrievalTrace
    trace=TraceCollector(enabled=True)
    with trace_context(trace,'r','case','x'):
        trace.record(RetrievalTrace(run_id='r',case_id='case',event='fallback',tool_call_id='x',fallback_reason='implicit_literal_empty'))
        call=ToolCall(call_id='x',name='search_chunks',arguments={'query':'q'})
        result=ToolExecutionResult(call_id='x',name='search_chunks',status='success',output=[candidate(1,'postgres_fts',0.7)],elapsed_ms=0)
        trace.sink.on_tool(call,result)
        trace.record(RetrievalTrace(run_id='r',case_id='case',event='fusion',tool_call_id='y',fusion_method='rrf'))
        call2=ToolCall(call_id='y',name='search_chunks',arguments={'query':'q','mode':'hybrid'})
        trace.sink.on_tool(call2,ToolExecutionResult(call_id='y',name='search_chunks',status='success',output=[candidate(1,'postgres_literal',0.03)],elapsed_ms=0))
    a,b=trace.candidate_records()
    assert (a.retrieval_mode,a.fallback_reason,a.score_type)==('fts','implicit_literal_empty','fts_rank')
    assert (b.retrieval_mode,b.fusion_method,b.retrieval_source,b.score_type)==('hybrid','rrf','postgres_literal','rrf')


def test_real_hybrid_flow_records_each_source_and_rrf_without_db(monkeypatch):
    from app.agent.paper_tools import search_chunks_hybrid
    from app.agent.tool_schemas import SearchChunksArgs
    from app.schemas.search import SearchResult
    import app.agent.paper_tools as paper
    monkeypatch.setattr(paper,'run_with_savepoint',lambda db,operation: operation())
    class Service:
        def search_chunks(self,query,*,mode,document_id,limit):
            return [SearchResult(**candidate(1,'postgres_literal' if mode=='literal' else 'postgres_fts',1.0 if mode=='literal' else 0.5))]
    args=SearchChunksArgs(query='q',mode='hybrid')
    plain=search_chunks_hybrid(None,Service(),args)
    trace=TraceCollector(enabled=True)
    with trace_context(trace,'run','case','call'):
        observed=search_chunks_hybrid(None,Service(),args)
        call=ToolCall(call_id='call',name='search_chunks',arguments={'query':'q','mode':'hybrid'})
        result=ToolExecutionResult(call_id='call',name='search_chunks',status='success',output=[x.model_dump() for x in observed],elapsed_ms=0)
        trace.sink.on_tool(call,result)
    assert plain==observed
    events=trace.candidate_records()
    assert [x.stage for x in events]==['pre_fusion:keyword_literal','pre_fusion:keyword_fts','tool_output']
    assert [x.score_type for x in events]==['literal_constant','fts_rank','rrf']
    assert events[-1].fusion_method=='rrf'


def test_mock_agent_trace_does_not_change_result_or_usage():
    from tests.test_research_agent import build_agent, tool_response, final_response
    def run(trace=None):
        agent,llm=build_agent([tool_response(),final_response()])
        if trace is None: out=agent.run('question')
        else:
            with trace_context(trace,'r','c',''):
                out=agent.run('question')
        return out,llm
    a,la=run(); trace=TraceCollector(enabled=True); b,lb=run(trace)
    assert (a.status,a.answer,a.llm_calls,a.tool_calls,a.total_tokens)==(b.status,b.answer,b.llm_calls,b.tool_calls,b.total_tokens)
    assert [x.output for x in a.tool_results]==[x.output for x in b.tool_results]
    assert la.calls==lb.calls and len(trace.candidate_records())==1


def test_fallback_fake_query_count_unchanged_and_reason_traced():
    from app.agent.paper_tools import search_chunks_with_default_fallback
    from app.agent.tool_schemas import SearchChunksArgs
    from app.schemas.search import SearchResult
    class Service:
        def __init__(self): self.calls=[]
        def search_chunks(self,query,*,mode,document_id,limit):
            self.calls.append(mode)
            return [] if mode=='literal' else [SearchResult(**candidate(1,'postgres_fts',0.5))]
    a,b=Service(),Service(); args=SearchChunksArgs(query='q'); plain=search_chunks_with_default_fallback(a,args)
    trace=TraceCollector(enabled=True)
    with trace_context(trace,'r','c','tool'):
        observed=search_chunks_with_default_fallback(b,args)
        call=ToolCall(call_id='tool',name='search_chunks',arguments={'query':'q'})
        trace.sink.on_tool(call,ToolExecutionResult(call_id='tool',name='search_chunks',status='success',output=[x.model_dump() for x in observed],elapsed_ms=0))
    assert plain==observed and a.calls==b.calls==['literal','fts']
    event,=trace.candidate_records()
    assert event.fallback_reason=='implicit_literal_empty' and event.retrieval_mode=='fts'
