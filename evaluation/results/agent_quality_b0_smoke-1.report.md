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
| A | literal | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 3.5137 | 69.2545 | 2 |
| A | fts | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 5.1214 | 21.8500 | 2 |
| A | hybrid | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 5.7297 | 6.6052 | 4 |
| B | literal | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 2.5475 | 2.5872 | 2 |
| B | fts | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 2.5957 | 3.0912 | 2 |
| B | hybrid | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 1.0000 | 5.2394 | 5.4104 | 4 |
| C | literal | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 3.0166 | 3.0166 | 1 |
| C | fts | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 3.8673 | 3.8673 | 1 |
| C | hybrid | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 4.1449 | 4.1449 | 2 |

## 失败分层（以 @20 为准）

| 组 | 模式 | hit | ranking | candidate | evidence_pool_truncated |
|---|---|---|---|---|---|
| A | literal | 2 | 0 | 0 | 0 |
| A | fts | 2 | 0 | 0 | 0 |
| A | hybrid | 2 | 0 | 0 | 0 |
| B | literal | 0 | 0 | 2 | 0 |
| B | fts | 2 | 0 | 0 | 0 |
| B | hybrid | 2 | 0 | 0 | 0 |
| C | literal | 0 | 0 | 1 | 0 |
| C | fts | 0 | 0 | 1 | 0 |
| C | hybrid | 0 | 0 | 1 | 0 |

## 两种 Recall 的边界

PostgreSQL Retrieval Recall (this benchmark) and Agent Collected Evidence Recall (M6-B 54.2%) have different denominators: the latter is capped by collect_evidence (max_evidence=10) and the tool budget. They must not be compared as the same metric.
- M6-B 冻结：anchors_hit 64/118 = 0.5424（Agent Collected Evidence Recall，受 max_evidence=10 与工具预算约束）。

## 局限

- A 组是锚点原文上界，不是真实用户查询召回率。
- document_id 固定为锚点所属文档，是「已知目标文档」上界；真实 Agent 可能不带该过滤。
- 离线基准不调用 LLM，不能据此宣称完整 Agent 质量提高。
- 证据池截断来自 Agent 层，离线 SQL 基准只能标注、不能直接观测。
