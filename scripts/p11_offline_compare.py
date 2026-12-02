import json, statistics
from pathlib import Path
from app.agent.evidence import collect_evidence
from app.agent.tool_executor import ToolExecutionResult
rows=json.loads(Path('evaluation/results/agent_quality_b0_20261124-wsl1.rows.json').read_text())
groups={}
for r in rows: groups.setdefault((r['group'],r['query_id']),{})[r['mode']]=r
for group in 'ABC':
    data=[v for (g,_),v in groups.items() if g==group and {'literal','fts'} <= v.keys()]
    old=new=fallback=oldsql=newsql=0
    oldtimes=[]; newtimes=[]
    for x in data:
        l,f=x['literal'],x['fts']; li=l['ranked_chunk_ids'][:5]; fi=f['ranked_chunk_ids'][:5]
        use=not li and not l['error_type']; chosen=fi if use else li
        old+=l['target_chunk_id'] in li; new+=l['target_chunk_id'] in chosen; fallback+=use
        oldsql+=l['sql_queries']; newsql+=l['sql_queries']+(f['sql_queries'] if use else 0)
        oldtimes.append(l['elapsed_ms']); newtimes.append(l['elapsed_ms']+(f['elapsed_ms'] if use else 0))
    print(group,len(data),old,new,fallback,oldsql,newsql,round(statistics.median(oldtimes),3),round(statistics.median(newtimes),3))
def row(i,doc,page): return dict(document_id=doc,chunk_id=i,title='fixture',page_start=page,page_end=page,content='fixture')
candidates=[row(i,1,1) for i in range(1,11)]+[row(11,2,1),row(12,3,1)]
r=ToolExecutionResult(call_id='a',name='search_chunks',status='success',output=candidates,elapsed_ms=0)
for label,ranked in [('old',False),('new',True)]:
    selected=collect_evidence([r],ranked=ranked)
    print(label,'anchors',len({11,12}&{x.chunk_id for x in selected}),'documents',len({x.document_id for x in selected}),'duplicates',len(selected)-len({(x.document_id,x.chunk_id) for x in selected}),'ids',[x.chunk_id for x in selected])
