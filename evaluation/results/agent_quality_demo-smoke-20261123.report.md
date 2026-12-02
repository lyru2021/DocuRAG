# Agent 质量评估报告（派生）

> 本报告由执行快照重新计算生成：未调用 Provider、未重跑 Agent。

## 1. 运行配置与数据集版本

- evaluation_run_id：`demo-smoke-20261123`
- 模式：recompute（源快照 demo_smoke，provider_invoked=False）
- Provider / Model：n/a (synthetic demo) / n/a (synthetic demo)
- dataset：agent_quality_v2，sha256 `080d38b499b2408d6a498140d8643fe9947cae7c9cb02d60996dac8a8be8c04b`
- git commit：`None`
- 报告生成器：agent-quality-report/1，生成时间 2026-11-23T10:50:13+00:00

## 2. 执行概况

- 计划 3 题，实际执行 3 题，跳过 0 题（原因：无）
- 状态分布：{"completed": 2, "llm_timeout": 1}

## 3. 工程失败统计

- n_runs=3，n_evaluable=2，工程失败=1
- 工具调用 3 次，成功率 3/3（n=3<10，只报计数）
- LLM 调用合计 7 次
- tokens：input 13600 / output 4300 / total 17900
- 延迟：p50 3200 ms，p95 30000 ms（nearest-rank）

## 4. 检索质量（自动，分母排除工程失败）

- questions=2，带锚点题=0
- 锚点命中：0/0（micro recall n/a）
- evidence_hit_rate：n/a（macro）
- 检索延迟 p95：36 ms

## 5. 引用质量（自动）

- 有引用审计的回答：2 / 有引用 2
- claims：total 4，supported 3，unsupported 1，page_mismatched 0
- citation_validity：3/4（n=4<10，只报计数）
- 引用来源正确率：3/4（n=4<10，只报计数）
- 页码对应准确性：4/4（n=4<10，只报计数）
- 逐字核验：verified 0，page_mismatch 0，quote_mismatch 0，not_found 0，rate 0/0 → n/a

## 6. 回答质量（自动列 + 人工列分表）

### 自动（弱代理，不代表语义正确）

- behavior_accuracy_auto：2/2（n=2<10，只报计数）
- answer_completeness（字符串级弱代理）：0.0/1（n=1<10，只报计数）
- false_abstention_rate：0/1（n=1<10，只报计数）
- abstention_rate_on_unanswerable：1/1（n=1<10，只报计数）
- unsupported_answer_rate：0/1（n=1<10，只报计数）
- claim_support_rate（自动）：n/a（只能人工标注）

### 人工（来自人审 CSV）

- 审核进度：2 reviewed / 0 未审 / 0 待修订，共 2 条记录（分母 = 人审表记录）
- 覆盖：2 条人审 / 3 条执行记录；未覆盖题 1 个
- claim_support：1/1（n=1<10，只报计数）（可判定 1，uncertain/not_applicable 不进分母）
- answer_completeness：2/2（n=2<10，只报计数）（可判定 2，uncertain/not_applicable 不进分母）
- refusal_correctness：2/2（n=2<10，只报计数）（可判定 2，uncertain/not_applicable 不进分母）

## 7. 失败分层与代表样本

- engineering=1，retrieval=0，citation=1，semantic=0，none=0，not_evaluated=1
- engineering（1 例，代表样本 ≤5）：c1-002
- citation（1 例，代表样本 ≤5）：c4-001
- not_evaluated（1 例）：未审核 / 未执行检查，不默认成功也不默认失败

## 8. Token、调用次数与费用

- 已记录用量：{"total_tokens": 17900}
- 估算费用：n/a（快照未携带价格配置）

## 9. 限制与结果解释边界

- answer_completeness（自动列）是字符串级弱代理，不代表语义完整；人工语义正确率只看 review.semantic_quality
- n < 10 的比率只报计数（reportable=false），不报百分比
- 0/0 的比率记 n/a，不写 0.0
- P95 为 nearest-rank 真实观测值，不插值
- 工程失败（llm_* / budget_exceeded / planning_failed）不进入业务指标分母
- 未审核 / 不可判定（uncertain）/ 不适用（not_applicable）单列，不默认成功
- 语义层只使用人工审核结果，未审核样本记为 not_evaluated；
- none 仅表示适用且必需的检查全部通过，不代表 Agent 具备普遍正确性；
- 摘要只含计数与记录引用，不含论文正文、答案原文、密钥或模型内部推理；
- not_evaluated 是状态占位，不是失败层，聚合时单列。
- 同一快照、相同人审记录与相同 generator 版本产出核心内容一致的报告；generated_at 为唯一非确定性字段，位于顶层，对比时剔除。
