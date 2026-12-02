"""Reproducible *constructed* collector comparison using read-only real retrieval.

B-0 A/B query text is evaluation-only, never part of production selection.
The candidate artifact contains paper extracts and is deliberately local.
"""
from __future__ import annotations
import hashlib, json, statistics, time, tracemalloc
from pathlib import Path
from sqlalchemy.orm import Session
from app.core.config import get_settings
from app.agent.evidence import collect_evidence
from app.agent.answer_citations import audit_answer_citations
from app.agent.tool_executor import ToolExecutionResult
from app.services.search_service import SearchService
from scripts.run_b0_retrieval_benchmark import build_read_only_engine, confirm_read_only, collect_corpus_fingerprint

ROOT=Path('evaluation/results/p11-acceptance')
ROOT.mkdir(parents=True,exist_ok=True)
queries=json.loads(Path('evaluation/questions/b0/agent_quality_b0_queries.json').read_text())['queries']
snapshot=json.loads(Path('evaluation/results/agent_quality_aq-20261123-192908.json').read_text())
history={c['question_id']:c for c in snapshot['cases']}
bycase={}
for q in queries:
    if q['group'] in ('A','B'):
        bycase.setdefault(q['case_id'],[]).append(q)
engine=build_read_only_engine(get_settings().DATABASE_URL)
allcases=[]
with Session(engine.execution_options(isolation_level='REPEATABLE READ')) as db:
    assert confirm_read_only(db)
    fingerprint=collect_corpus_fingerprint(db)
    service=SearchService(db)
    for case_id in sorted(bycase):
        results=[]
        qs=sorted(bycase[case_id],key=lambda x:(x['anchor_index'], x['group']))
        # Real, deliberately broad top-5 calls first exercise a full collector;
        # these fixed terms do not depend on the evaluation anchors.
        for document_id in sorted({q['document_id'] for q in qs}):
            for term in ('the', 'model'):
                hits=service.search_chunks(term, mode='literal', document_id=document_id, limit=5)
                results.append({'query_id':f'broad:{document_id}:{term}','mode':'literal','rows':[h.model_dump(mode='json') for h in hits]})
        for q in qs:
            mode='literal' if q['group']=='A' else 'fts'
            hits=service.search_chunks(q['query'], mode=mode, document_id=q['document_id'],limit=5)
            results.append({'query_id':q['query_id'],'mode':mode,'rows':[h.model_dump(mode='json') for h in hits]})
        allcases.append({'case_id':case_id,'anchors':[{'document_id':q['document_id'],'chunk_id':q['target_chunk_id']} for q in qs if q['group']=='A'],'calls':results})
engine.dispose()
artifact={'method':'constructed_broad_literal_then_b0_a_literal_b_fts_top5_per_anchor','corpus_fingerprint':fingerprint,'dataset_sha256':snapshot['dataset_sha256'],'cases':allcases}
raw=json.dumps(artifact,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
(ROOT/'collector_candidates.json').write_bytes(raw)
per=[]; old_times=[]; new_times=[]
for case in allcases:
    results=[ToolExecutionResult(call_id=str(i),name='search_chunks',status='success',output=c['rows'],elapsed_ms=0) for i,c in enumerate(case['calls'])]
    old=collect_evidence(results,ranked=False); new=collect_evidence(results)
    oldkeys={(e.document_id,e.chunk_id) for e in old}; newkeys={(e.document_id,e.chunk_id) for e in new}
    candidates=[r for call in case['calls'] for r in call['rows']]
    reverse=[ToolExecutionResult(call_id='reversed',name='search_chunks',status='success',output=list(reversed(candidates)),elapsed_ms=0)]
    rev=collect_evidence(reverse)
    hist=history[case['case_id']]; answer=hist.get('answer') or ''
    ca=audit_answer_citations(answer,old); cb=audit_answer_citations(answer,new)
    for ranked, timings in ((False,old_times),(True,new_times)):
        for _ in range(20):
            start=time.process_time_ns(); collect_evidence(results,ranked=ranked); timings.append(time.process_time_ns()-start)
    per.append({'case_id':case['case_id'],'candidate_unique':len({(r['document_id'],r['chunk_id']) for r in candidates}),
      'anchors_total':len(case['anchors']),'old_anchor_hits':sum((a['document_id'],a['chunk_id']) in oldkeys for a in case['anchors']),
      'new_anchor_hits':sum((a['document_id'],a['chunk_id']) in newkeys for a in case['anchors']),
      'old_docs':len({e.document_id for e in old}),'new_docs':len({e.document_id for e in new}),
      'old_ids':sorted([list(x) for x in oldkeys]),'new_ids':sorted([list(x) for x in newkeys]),
      'replacements':len(newkeys-oldkeys), 'reverse_set_equal':newkeys=={(e.document_id,e.chunk_id) for e in rev},
      'reverse_order_equal':[(e.document_id,e.chunk_id) for e in new]==[(e.document_id,e.chunk_id) for e in rev],
      'historical_answer_claims':ca.total_claims,'old_supported':ca.supported,'new_supported':cb.supported,
      'old_supported_spans':sorted(set(c.span for c in __import__('app.agent.answer_citations',fromlist=['extract_citation_claims']).extract_citation_claims(answer))-set(c.span for c in ca.unsupported+ca.page_mismatched)),
      'new_supported_spans':sorted(set(c.span for c in __import__('app.agent.answer_citations',fromlist=['extract_citation_claims']).extract_citation_claims(answer))-set(c.span for c in cb.unsupported+cb.page_mismatched))})
def mem(ranked):
    tracemalloc.start()
    for case in allcases:
        results=[ToolExecutionResult(call_id=str(i),name='search_chunks',status='success',output=c['rows'],elapsed_ms=0) for i,c in enumerate(case['calls'])]
        collect_evidence(results,ranked=ranked)
    _,peak=tracemalloc.get_traced_memory();tracemalloc.stop();return peak
out={'candidate_sha256':hashlib.sha256(raw).hexdigest(),'candidate_file':str(ROOT/'collector_candidates.json'),'corpus_fingerprint':fingerprint,
     'old_cpu_median_us':statistics.median(old_times)/1000,'new_cpu_median_us':statistics.median(new_times)/1000,
     'old_tracemalloc_peak_bytes':mem(False),'new_tracemalloc_peak_bytes':mem(True),'cpu_samples_each':len(old_times),'cases':per}
(ROOT/'collector_comparison.json').write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps({k:v for k,v in out.items() if k!='cases'},ensure_ascii=False,indent=2))
print('cases',len(per),'anchors',sum(x['anchors_total'] for x in per),'hits',sum(x['old_anchor_hits'] for x in per),sum(x['new_anchor_hits'] for x in per),'overflow',sum(x['candidate_unique']>10 for x in per),'replacement_cases',sum(x['replacements']>0 for x in per),'replaced',sum(x['replacements'] for x in per),'doc_coverage',sum(x['old_docs'] for x in per),sum(x['new_docs'] for x in per),'reversed_set_differences',sum(not x['reverse_set_equal'] for x in per),'reversed_order_differences',sum(not x['reverse_order_equal'] for x in per),'citations_supported',sum(x['old_supported'] for x in per),sum(x['new_supported'] for x in per),'lost_supported_spans',sum(len({tuple(a) for a in x['old_supported_spans']}-{tuple(a) for a in x['new_supported_spans']}) for x in per))
