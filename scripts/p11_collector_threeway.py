"""Compare immutable P1-1 candidate snapshot; no DB access or model calls."""
import hashlib,json,statistics,time,tracemalloc
from pathlib import Path
from app.agent.evidence import collect_evidence,AgentEvidence
from app.agent.answer_citations import audit_answer_citations,extract_citation_claims
from app.agent.tool_executor import ToolExecutionResult
root=Path('evaluation/results/p11-acceptance')
raw=(root/'collector_candidates.json').read_bytes()
assert hashlib.sha256(raw).hexdigest()=='9f12ea2bb58ef44d71906728108b969d10529edd927b425e0d37790b353f8d13'
source=json.loads(raw); prior=json.loads((root/'collector_comparison.json').read_text(encoding='utf-8'))
history={x['question_id']:x for x in json.loads(Path('evaluation/results/agent_quality_aq-20261123-192908.json').read_text(encoding='utf-8'))['cases']}
prior={x['case_id']:x for x in prior['cases']}
def baseline_b(results):
    # Frozen inputs contain successful search outputs only: exact set is empty.
    entries={}
    for r in results:
        for c in r.output:
            x=AgentEvidence.model_validate({key:c.get(key) for key in AgentEvidence.model_fields})
            entries.setdefault((x.document_id,x.chunk_id),x)
    if len(entries)<=10:return list(entries.values())
    remaining=sorted(entries.values(),key=lambda x:(x.document_id,x.page_start,x.page_end,x.chunk_id)); selected=[]
    while remaining and len(selected)<10:
        docs={x.document_id for x in selected}; pages={(x.document_id,x.page_start,x.page_end) for x in selected}
        best=min(remaining,key=lambda x:(x.document_id in docs,(x.document_id,x.page_start,x.page_end) in pages,x.document_id,x.page_start,x.page_end,x.chunk_id))
        selected.append(best);remaining.remove(best)
    return selected
cases=[];times={'A':[],'B':[],'C':[]}; captured=[]
for case in source['cases']:
    results=[ToolExecutionResult(call_id=str(i),name='search_chunks',status='success',output=c['rows'],elapsed_ms=0) for i,c in enumerate(case['calls'])]
    variants={'A':lambda:collect_evidence(results,ranked=False),'B':lambda:baseline_b(results),'C':lambda:collect_evidence(results)}
    answers={k:f() for k,f in variants.items()}; captured.append(results)
    assert sorted([list((x.document_id,x.chunk_id)) for x in answers['B']])==prior[case['case_id']]['new_ids']
    ans=history[case['case_id']].get('answer') or ''; claims=extract_citation_claims(ans); record={'case_id':case['case_id'],'anchors':case['anchors'],'variants':{}}
    for label,ev in answers.items():
        keys={(x.document_id,x.chunk_id) for x in ev}; audit=audit_answer_citations(ans,ev)
        unsupported={x.span for x in audit.unsupported+audit.page_mismatched}; supported={c.span for c in claims}-unsupported
        record['variants'][label]={'anchors':sum((x['document_id'],x['chunk_id']) in keys for x in case['anchors']),'docs':len({x.document_id for x in ev}),'supported_spans':sorted([list(s) for s in supported]),'ids':[list((x.document_id,x.chunk_id)) for x in ev]}
        for _ in range(20):
            start=time.process_time_ns(); variants[label](); times[label].append(time.process_time_ns()-start)
    cases.append(record)
def peak(label):
    tracemalloc.start()
    for rs in captured:
        if label=='A': collect_evidence(rs,ranked=False)
        elif label=='B': baseline_b(rs)
        else: collect_evidence(rs)
    _,x=tracemalloc.get_traced_memory();tracemalloc.stop();return x
summary={}
for label in 'ABC':
    x=[v['variants'][label] for v in cases]
    single=[v for v in cases if len(v['anchors'])>1 and len({a['document_id'] for a in v['anchors']})==1 and len({a['chunk_id'] for a in v['anchors']})>1]
    gained=lost=0
    for v in cases:
        a={tuple(s) for s in v['variants']['A']['supported_spans']};b={tuple(s) for s in v['variants'][label]['supported_spans']};gained+=len(b-a);lost+=len(a-b)
    summary[label]={'anchors':sum(y['anchors'] for y in x),'single_multi_all':sum(v['variants'][label]['anchors']==len(v['anchors']) for v in single),'docs_sum':sum(y['docs'] for y in x),'supported_citations':sum(len(y['supported_spans']) for y in x),'citations_gained_vs_A':gained,'citations_lost_vs_A':lost,'cpu_median_us':round(statistics.median(times[label])/1000,2),'tracemalloc_peak_bytes':peak(label)}
out={'candidate_sha256':hashlib.sha256(raw).hexdigest(),'summary':summary,'cases':cases}
(root/'collector_threeway.json').write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps(summary,indent=2))
