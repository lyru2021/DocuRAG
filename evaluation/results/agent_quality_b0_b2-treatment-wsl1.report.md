# P1-1 / B-0 检索离线基准报告

- 类型：**Retrieval Offline Evaluation**
- 状态：`measured`
- Agent 质量结论：False（不得据此宣称质量提升）
- 题集指纹：`080d38b499b2408d6a498140d8643fe9947cae7c9cb02d60996dac8a8be8c04b`
- 查询集指纹：`566379ee1ffbe2e8977aa2e65ed454b1574e0ece6f11b867be075bd87fec7e33`
- top-k：[5, 10, 20]；模式：['literal', 'fts', 'hybrid']

> A 组为锚点原文上界，**不是**真实用户查询召回率；三组独立报告。

## Recall@5 / @10 / @20 对照

| 组 | 模式 | Recall@5 | Recall@10 | Recall@20 | 候选命中率 | 全锚点命中率 | P50(ms) | P95(ms) | SQL次数 |
|---|---|---|---|---|---|---|---|---|---|
| A | literal | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 2.1200 | 4.0578 | 118 |
| A | fts | 0.9661 | 0.9915 | 1.0000 | 1.0000 | 1.0000 | 13.2747 | 31.6607 | 118 |
| A | hybrid | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 15.1445 | 36.1086 | 236 |
| B | literal | 0.1610 | 0.1610 | 0.1610 | 0.1610 | 0.0317 | 1.5371 | 2.5048 | 118 |
| B | fts | 0.9237 | 0.9746 | 0.9915 | 0.9915 | 0.9841 | 10.6498 | 25.8874 | 118 |
| B | hybrid | 0.9322 | 0.9831 | 1.0000 | 1.0000 | 1.0000 | 12.2161 | 27.2335 | 236 |
| C | literal | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 1.3706 | 2.2298 | 118 |
| C | fts | 0.3136 | 0.3983 | 0.5847 | 0.5847 | 0.3810 | 10.6100 | 25.3061 | 118 |
| C | hybrid | 0.3136 | 0.3983 | 0.5847 | 0.5847 | 0.3810 | 12.0301 | 26.9031 | 236 |

## 失败分层（以 @20 为准）

| 组 | 模式 | hit | ranking | candidate | evidence_pool_truncated |
|---|---|---|---|---|---|
| A | literal | 118 | 0 | 0 | 0 |
| A | fts | 118 | 0 | 0 | 0 |
| A | hybrid | 118 | 0 | 0 | 0 |
| B | literal | 19 | 0 | 99 | 0 |
| B | fts | 117 | 0 | 1 | 0 |
| B | hybrid | 118 | 0 | 0 | 0 |
| C | literal | 0 | 0 | 118 | 0 |
| C | fts | 69 | 0 | 49 | 0 |
| C | hybrid | 69 | 0 | 49 | 0 |

## 两种 Recall 的边界

PostgreSQL Retrieval Recall (this benchmark) and Agent Collected Evidence Recall (M6-B 54.2%) have different denominators: the latter is capped by collect_evidence (max_evidence=10) and the tool budget. They must not be compared as the same metric.
- M6-B 冻结：anchors_hit 64/118 = 0.5424（Agent Collected Evidence Recall，受 max_evidence=10 与工具预算约束）。

## 局限

- A 组是锚点原文上界，不是真实用户查询召回率。
- document_id 固定为锚点所属文档，是「已知目标文档」上界；真实 Agent 可能不带该过滤。
- 离线基准不调用 LLM，不能据此宣称完整 Agent 质量提高。
- 证据池截断来自 Agent 层，离线 SQL 基准只能标注、不能直接观测。
