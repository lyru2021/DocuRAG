import hashlib,json
from pathlib import Path
from app.evaluation.agent_quality.dataset import load_dataset,dataset_sha256
root=Path('evaluation/results/p11-acceptance'); root.mkdir(exist_ok=True)
source=Path('evaluation/questions/v2/agent_quality_v2.json'); original=json.loads(source.read_text(encoding='utf-8'))
ids=['c1-001','c1-003','c1-008','c1-016','c2-001','c2-004','c4-001','c4-008']
cases=[c for c in original['cases'] if c['question_id'] in ids]
assert len(cases)==len(ids) and all(c['endpoint']=='query' for c in cases)
subset={'version':original['version'],'description':original['description'],'cases':cases}
path=root/'smoke_subset.json'; path.write_text(json.dumps(subset,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
print('parent_sha256',dataset_sha256(load_dataset(source)),'subset_sha256',dataset_sha256(load_dataset(path)),'file_sha256',hashlib.sha256(path.read_bytes()).hexdigest(),'cases',[x['question_id'] for x in cases])
