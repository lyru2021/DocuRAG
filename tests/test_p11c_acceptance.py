"""P1-1C: real PostgreSQL and concurrent Agent boundary checks."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import threading

import pytest
from sqlalchemy import event

from app.agent.evidence import collect_evidence
from app.agent.paper_tools import build_paper_tool_registry
from app.agent.tool_executor import ToolExecutor
from app.agent.tool_schemas import ToolCall
from app.evaluation.agent_quality.retrieval_trace import TraceCollector, trace_context
from app.models.document import Chunk, Document


@pytest.mark.parametrize('mode,query', [('literal','alpha'),('fts','alpha beta'),('default','beta intervening'),('hybrid','alpha beta'),('invalid','   ')])
def test_postgres_trace_sql_and_results_unchanged(db_session,mode,query):
    doc=Document(title='p11c isolation',filename='p11c.txt',parse_status='parsed')
    db_session.add(doc); db_session.flush()
    db_session.add_all([Chunk(document_id=doc.id,chunk_index=i,content=s,page_start=i+1,page_end=i+1) for i,s in enumerate(['alpha intervening beta','alpha beta','other alpha text'])]); db_session.flush()
    args={'query':query,'document_id':doc.id,'limit':5}
    if mode not in ('default','invalid'): args['mode']=mode
    def once(enabled):
        sql=[]; conn=db_session.connection()
        def observe(conn,cursor,statement,parameters,context,executemany): sql.append(statement)
        event.listen(conn,'before_cursor_execute',observe)
        trace=TraceCollector(enabled=enabled)
        try:
            with trace_context(trace,'run',mode,''):
                registry=build_paper_tool_registry(lambda: nullcontext(db_session))
                result=ToolExecutor(registry,max_calls=10).execute(ToolCall(call_id='same',name='search_chunks',arguments=args))
                evidence=collect_evidence([result])
        finally: event.remove(conn,'before_cursor_execute',observe)
        return (result.status,result.error_type,result.output,[x.model_dump() for x in evidence],len(sql),trace)
    off=once(False); on=once(True)
    assert off[:5]==on[:5]
    assert not off[5].candidate_records()
    if on[0]=='success' and on[2]: assert on[5].candidate_records()
    if mode == 'default': assert any(x.fallback_reason == 'implicit_literal_empty' for x in on[5].candidate_records())
    print(f'P11C {mode} sql_off={off[4]} sql_on={on[4]} status={off[0]} results={len(off[2] or [])}')


def test_concurrent_agents_separate_context_and_trace_failure():
    from tests.test_research_agent import build_agent,tool_response,final_response
    barrier=threading.Barrier(4)
    def run(index):
        trace=TraceCollector(enabled=True)
        agent,llm=build_agent([tool_response(),final_response()])
        if index==2:
            def fail_llm(*args, **kwargs): raise RuntimeError('request failure')
            agent.llm.generate=fail_llm
        if index==3:
            def broken(*args,**kwargs): raise RuntimeError('trace failure')
            trace.sink.on_tool=broken
        with trace_context(trace,'run',f'case-{index}',''):
            barrier.wait(timeout=10)
            outcome=agent.run(f'question {index}')
            collect_evidence(outcome.tool_results)
        return outcome, trace.candidate_records()
    with ThreadPoolExecutor(max_workers=4) as pool:
        outputs=list(pool.map(run,range(4)))
    for i,(out,records) in enumerate(outputs):
        if i == 2:
            assert out.status=='llm_error' and not records
            continue
        assert out.status=='completed' and out.tool_calls==1 and out.llm_calls==2
        assert all(x.case_id==f'case-{i}' and x.tool_call_id=='call_1' for x in records)
        if i!=3: assert records
