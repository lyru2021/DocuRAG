import json
from app.agent.answer_citations import extract_citation_claims, audit_answer_citations
from app.agent.evidence import collect_evidence
from app.agent.tool_executor import ToolExecutionResult
c=json.load(open('evaluation/results/p11-acceptance/collector_candidates.json',encoding='utf-8'))['cases']; h={x['question_id']:x for x in json.load(open('evaluation/results/agent_quality_aq-20261123-192908.json',encoding='utf-8'))['cases']}
for case in c:
 r=[ToolExecutionResult(call_id=str(i),name='search_chunks',status='success',output=x['rows'],elapsed_ms=0) for i,x in enumerate(case['calls'])]; o=collect_evidence(r,ranked=False); n=collect_evidence(r); ans=h[case['case_id']]['answer'] or ''; a=audit_answer_citations(ans,o); b=audit_answer_citations(ans,n); lost={x.span for x in b.unsupported+b.page_mismatched}-{x.span for x in a.unsupported+a.page_mismatched}
 if lost:
  print('\n',case['case_id'],'anchors',[(x['document_id'],x['chunk_id']) for x in case['anchors']]); print('removed',[(x.document_id,x.chunk_id,x.page_start) for x in o if (x.document_id,x.chunk_id) not in {(e.document_id,e.chunk_id) for e in n}]); print('added',[(x.document_id,x.chunk_id,x.page_start) for x in n if (x.document_id,x.chunk_id) not in {(e.document_id,e.chunk_id) for e in o}]);
  for claim in extract_citation_claims(ans):
   if claim.span in lost: print('LOST',claim.model_dump(exclude={'span'}),'text',repr(ans[claim.span[0]:claim.span[1]]))
