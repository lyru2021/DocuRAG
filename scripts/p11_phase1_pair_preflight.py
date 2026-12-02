"""P1-1 phase-one paired-control preflight. No DB or model calls."""
from __future__ import annotations
import hashlib, json, subprocess, sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
EXPECTED={
 'evaluation/questions/v2/agent_quality_v2.json':'bcea2a7973b84b9ba71fbb0dd2a638c9ccefdf0c87bd8f220ab6b4cd5fd75d36',
 'evaluation/results/agent_quality_aq-20261123-192908.json':'00ed2cdbac5a3314ff38a921066a9a5f14d2ac5453d5346717595de61aff9d09',
 'evaluation/results/agent_quality_m6c_manifest.json':'8861ace58903d175e4f278fc0d015dd3337ed1e523e6e5ee45b294770a36b6f0',
}
def sha(path): return hashlib.sha256(path.read_bytes()).hexdigest()
def main():
    checks={name:sha(ROOT/name)==expected for name,expected in EXPECTED.items()}
    dataset=json.loads((ROOT/'evaluation/questions/v2/agent_quality_v2.json').read_text(encoding='utf8'))
    cases=dataset['cases']; checks['dataset_90_118_query']=len(cases)==90 and sum(len(c['expected_evidence']) for c in cases)==118 and all(c['endpoint']=='query' for c in cases)
    head=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
    historical=subprocess.check_output(['git','show','HEAD:app/agent/paper_tools.py'],cwd=ROOT)
    checks['head_original_single_search']='search_chunks_with_default_fallback' not in historical.decode('utf8') and b'return service.search_chunks(' in historical
    paths=['app/agent/research_agent.py','app/agent/evidence.py','app/agent/paper_tools.py','app/agent/tool_executor.py','app/evaluation/agent_quality/metrics.py','app/evaluation/agent_quality/diagnostics.py','app/evaluation/agent_quality/report.py','app/evaluation/agent_quality/human_review.py']
    print(json.dumps({'kind':'non_paid_preflight','status':'PASS' if all(checks.values()) else 'FAIL','checks':checks,'head':head,'head_paper_tools_sha256':hashlib.sha256(historical).hexdigest(),'current_file_sha256':{p:sha(ROOT/p) for p in paths},'restrictions':['No paid runner is provided; not ready for paid A/B','Corpus/model runtime fingerprints and numeric cost guards are NOT established','HEAD alone does not reproduce uncommitted M6 baseline']},ensure_ascii=False,indent=2))
    return 0 if all(checks.values()) else 1
if __name__=='__main__':sys.exit(main())
