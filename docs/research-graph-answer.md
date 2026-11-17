# P0-2：科研 Graph 的最终回答与证据矩阵

## 本次修改与复现

旧 `answer_node()` 不读取证据矩阵，始终返回 `insufficient_evidence` 和
“未找到充分证据”。因此，即使初检和补检生成了有效引文，最终回答也会拒绝展示。

本次生产代码只修改 `app/agent/research_graph.py` 的导入和 `answer_node()`。
复用 `attach_verified_facts()`、`judge_evidence_coverage()` 和
`render_research_report()`，不额外调用模型或数据库。
P0-1、Planner、模型适配器和其他整改项保持原样。

新增测试 `tests/test_research_answer.py`，并更新两处将旧错误行为固定为预期的测试：
`tests/test_research_supplement.py` 和 `tests/test_research_recheck_integration.py`。
原有来源、预算、补检次数等断言保留；最终回答增加引文、来源和待审核标志断言。

```bash
python -m scripts.run_tests -q --tb=short tests -k \
  'research or evidence_matrix or evidence_judge or fact_grounding'
python -m scripts.run_tests -q --tb=short
```

本次实际结果：首批回归测试在旧代码上 11 项失败、1 项通过；最终新增用例共 15 项。
针对性测试 112 项通过，完整测试 508 项通过、0 项失败，均有 6 条现有依赖弃用警告。
未调用真实模型。完整测试使用项目已有入口校验专用测试库。

## 节点如何更新状态

LangGraph 节点返回的是状态增量：例如返回 `evidence_matrix` 会替换该字段，
而没有返回的 `evidence`、`fact_verifications` 和 `extraction_usage` 会继续保留。
`steps` 由各节点显式追加，记录成功、失败或跳过。

| 节点 | 写入的主要状态 | 含义 |
|---|---|---|
| `plan` | `retrieval_plan`、`status`、`steps` | 为明确的论文对象生成检索任务；规划失败直接去回答 |
| `retrieve` | `evidence`、`tool_calls`、`status`、`steps` | 执行受控工具，保留成功返回的候选原文 |
| `classify_fields` | `field_candidates`、`status`、`steps` | 将原文分类为方法、实验条件、结论候选；分类不证明正确性 |
| `extract_facts` | `fact_verifications`、`extraction_usage`、`steps` | 模型提出陈述，引文由后端核验；失败保留已有原文 |
| `matrix` | `evidence_matrix`、`status`、`steps` | 为计划中的论文建立矩阵行，包括未检索到证据的论文 |
| `evidence_judge` | `evidence_judgement`、`supplementary_tasks`、`status`、`steps` | 检查各论文的三个字段是否有核验引文，决定是否补检 |
| `supplement` | 合并后的 `evidence`、新增证据、调用次数、轮数等 | 只补一轮，共用工具预算，保留初检结果 |
| `supplementary_facts` | 追加的核验事实和累计用量、`steps` | 只处理新增原文；失败不清空初检有效事实 |
| `evidence_recheck` | 最后一次中间覆盖判断、`status`、`steps` | 补检后复核，不开启第二轮补检 |
| `final_matrix` | `evidence_matrix`、`steps` | 重新匹配真实来源，将有效事实放进 `quote_verified_facts` |
| `answer` | `answer`、最终 `status`、安全矩阵、最终覆盖判断、`steps` | 用实际保留的引文生成确定性报告 |

## 为什么以最终矩阵为依据

`fact_verifications` 是过程记录，其中可能包含已拒绝的事实。
`evidence_judgement` 是中间统计，可能早于最终过滤。
最终矩阵的 `quote_verified_facts` 才是最后接纳的引文集合。

回答节点只复核矩阵已经接纳的记录，不从中间状态重新引入被过滤的事实。
它复用现有校验器检查文档、Chunk、页码和原文子串；再重新计算覆盖情况，
使输出矩阵、覆盖判断与最终文字使用同一批引文。

同一 `(document_id, chunk_id)` 如果出现不同正文或页码，则该来源存在记录冲突。
回答节点排除这一来源的引文，保留其他可靠来源，并给出明确警告。
原始 `evidence` 和 `fact_verifications` 继续保留以供审计，不原地修改输入状态。
相同记录的重复不会导致有效引文被排除。

## 如何决定最终状态

| 最终可用内容 | `status` | 回答 |
|---|---|---|
| 没有矩阵内可用候选原文，也没有有效引文 | `insufficient_evidence` | 保留原有“未找到充分证据”；存在来源冲突时追加警告 |
| 有候选原文，但尚无已核验陈述 | `partial_evidence` | 明确有候选原文、尚无通过引文核验的陈述 |
| 有有效引文，但任一计划论文的字段仍缺失 | `partial_evidence` | 展示有效引文与来源，缺失字段继续标记不足 |
| 至少两篇计划论文的三个字段都有有效引文 | `quote_verified` | 说明引文覆盖充分、语义正确性仍待人工审核 |

仍使用已有 `ResearchState.status: str`，不增加顶层状态字段，不修改公共 HTTP API。
对旧状态字符串进行比较的 Graph 调用方，需要识别新增的两个终态。

上游发生失败并不意味着必须抹掉整个研究结果。
例如初检已得到真实引文、补检提取超时，最终仍可返回部分证据，同时提示部分步骤失败。
节点的 `steps.status=success` 表示回答渲染成功，不表示此前所有步骤都成功。
如果引文覆盖已经完整，某个冗余步骤失败也不会将引文变为无效；失败记录和提示仍保留。

## 引文核验不是语义核验

矩阵字段的 `method.status` 等状态用于表达陈述是否获得语义支持。
`quote_verified_facts` 只证明引用文字和来源匹配，因此不能据此将字段改为 `supported`。
本次没有进行这种升级。

报告沿用现有渲染器：分别展示模型陈述、精确引文、文档/Chunk/页码，
并标明“引用已核验，陈述待审核”；不自动生成性能优劣或因果结论。

如果两个不同原文片段提出相反陈述，但各自来源和引文都匹配，
这属于语义冲突，不能仅凭字符串匹配自动判断哪一方正确。
回答会并列展示，并保留人工审核提示。
这与同一 Chunk 的正文或页码自相矛盾不同，后者会被排除。

## 尚存边界

- 字段覆盖充分不等于回答完整性、科研结论或语义准确性已经得到独立验证。
- 原文解析质量仍受既有 PDF 提取策略影响。
- 只展示本次矩阵内、来源一致的引文，不引入额外模型判断或新的检索流程。
- 本次测试证明状态和报告的一致性，不代替真实论文的人工语义审核。
