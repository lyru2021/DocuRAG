# P1-1 Agent 检索链路整改报告

## 结论与验收

**工程测试通过，但本次任务的完整验收未通过。** 已实现受控的默认检索回退、证据池结构化选择和评估 Trace；未完成真实候选集的 Collector 对照、完整 Agent 真实模型对照、重复检索优化与预算耗尽原因的细分。无法声称正式 Agent Evidence Recall 提升。此次没有调用付费模型、修改冻结基线、执行数据库迁移、提交或推送，也没有更新此前云端部署。

## 已确认缺陷和处理

1. `/agent/query` 的 `search_chunks` 参数模型默认 literal；显式 mode 可为 literal、fts 或 hybrid。旧 handler 未区分省略与显式 literal，默认 literal 空结果直接结束。现借助 Pydantic `model_fields_set` 区分：省略时 literal 命中直接返回，空结果只执行一次 AND-FTS；显式模式不改变。FTS 异常保留原有工具异常边界。一次模型工具调用最多两路检索，计费仍为一次工具调用，模型显式 hybrid 仍沿用原实现；`fts_or_enabled=False` 未更改。
2. Collector 原先满池立即返回，后续文档、页面和精确证据被丢弃；`(document_id, chunk_id)` 仍去重，上限仍为 10。现在完整读取候选，不比较 literal、FTS、RRF 不同量纲的 score，优先保留 `get_evidence` 精确读取，再按文档、页覆盖和稳定 ID 选择。未满池保留输入顺序；`ranked=False` 用于离线重放旧算法。**精确读取表示模型曾请求，不保证与问题相关**；文档、页覆盖也不是相关性信号，稳定 ID 只是平局裁决，可能丢失高相关候选和模型答案实际引用的片段。超过 10 个精确证据时无法全部保护。这些风险需要真实候选及引用级评估。
3. 不同 call ID、相同参数的搜索会重复 SQL。曾先行验证此问题，但跨调用缓存会屏蔽并发入库或删除造成的数据变化，并与现有工具执行契约冲突；因此撤销缓存，保留原执行与计数语义。无效参数已有 `invalid_arguments`；调用上限、token 限额和 forced-answer 原逻辑未改，未新增预算耗尽细分原因。重复调用问题仍未解决。
4. 扩展已有 `retrieval_trace.py`：启用评估 context 后，工具记录和 fallback 旁路记录包含运行、题目、调用 ID、查询哈希、模式、文档、limit、结果 ID/顺序、fallback 原因、额外 SQL 计数、耗时和错误类型；只有明确允许才记录原查询。SQL 计数基于该 Session 连接的监听器，监听不可用时记为 null，不伪造数字。未启用时不安装 SQL 监听；Trace 不进入公共响应。用于评估的调用者仍需显式绑定 `trace_context`，未建立正式评估批量导出链路；Trace 开关和异常路径尚未覆盖全部端到端组合。

## 文件与范围

本次修改 `app/agent/evidence.py`、`app/agent/paper_tools.py`、`app/agent/tool_executor.py`、`app/evaluation/agent_quality/retrieval_trace.py`，新增 `tests/test_p11_remediation.py` 和 `scripts/p11_offline_compare.py`。额外模块用于连接现有工具执行器与评估遥测，未改公共响应模型。工作区开始时已有大量未提交、未跟踪内容（包括 ResearchAgent、API、配置、B-0/P0-4 产物及 README 删除），本次保留；不能将整个 `git diff` 都归因于本任务。

## 测试先行与回归

修改实现前运行 `tests/test_p11_remediation.py` 的前三个测试：3 failed，分别是新文档被满池丢弃、后续精确证据被丢弃、相同搜索重复执行。第四个 fallback 测试在旧版以 helper 不存在的 ImportError 失败，属于新接口缺失的证据，而非行为级失败。随后缓存方案因读一致性和现有契约问题撤销，相应测试改为断言原有实时读取行为，不能算重复检索缺陷已修复。

WSL、独立 `docurag_test` PostgreSQL、mock provider 下最终执行：`APP_ENV=test AUTH_ENABLED=false ENV_FILE=.env.test LLM_PROVIDER=mock .venv/bin/python -m pytest -q --disable-warnings`，**964 passed，6 warnings**。其中新增整改测试 8 个，覆盖默认/显式模式、命中、空结果、异常和真实 PostgreSQL 回退 SQL 数；现有测试覆盖 Agent、引用、检索、PostgreSQL 与 Collector。测试数据库由现有 fixture 事务回滚隔离。测试覆盖并非任务书所列所有交叉组合；尤其重复搜索优化、全链路 Trace、全部预算边界和真实生产负载未得到充分验证。

`git diff --check` 针对本次已跟踪实现文件通过；全工作区仍提示先前已存在的 `app/core/auth.py:78` 文件尾空行。M6-C manifest 的 `.sha256` 校验通过，快照 SHA256 为 `00ed2cdbac5a3314ff38a921066a9a5f14d2ac5453d5346717595de61aff9d09`，通过既有 `verify_frozen_inputs()`；M6-C manifest SHA256 为 `8861ace58903d175e4f278fc0d015dd3337ed1e523e6e5ee45b294770a36b6f0`；题集文件字节哈希 `bcea2a7973b84b9ba71fbb0dd2a638c9ccefdf0c87bd8f220ab6b4cd5fd75d36` 与 manifest 一致。这不等于对所有历史文件均有独立冻结前后哈希记录。

## 非付费离线对照

运行 `.venv/bin/python -m scripts.p11_offline_compare`。A 使用 B-0 已保存的 1062 行历史检索候选，对 354 组固定输入离线模拟：原 literal top-5 与「literal 空时使用同组 FTS top-5」。这是**反事实重放，并非本轮重跑 PostgreSQL 的端到端耗时**；B-0 每路 SQL 数按历史检索器口径，时延是旧 literal 与 FTS 独立测量值相加的估算，并非新的实测百分位。三组是不同难度、目标文档已知的人工检索输入，A 是锚点原文上界。

| 组 | 输入数 | 旧锚点命中@5 | 模拟新命中@5 | fallback | 历史 SQL 次数旧→模拟新 | 历史延迟中位数估算 ms 旧→新 |
|---|---:|---:|---:|---:|---:|---:|
| A | 118 | 118 | 118 | 0 | 118→118 | 2.744→2.744 |
| B | 118 | 19 | 110 | 99 | 118→217 | 1.641→5.519 |
| C | 118 | 0 | 0 | 118 | 118→236 | 1.380→5.460 |

B 使用独立合成候选：10 条同文档同页，再加入两个不同文档的候选；以最后两条作为**仅评估用的合成锚点**。旧算法锚点 0/2、文档覆盖 1，新算法 2/2、文档覆盖 3；各 10 条、重复 0，新替换 2 条，引用字段来自候选且该样例归属错误 0。该例不代表真实语料质量；M6-B 没有完整历史候选遥测，不能重放为真实旧 Collector 结果。这里不产生工具或 SQL 调用，未测稳定性能分布；真实候选锚点、引用归属、无效请求和替换效果均未验证。

C 是完整 Agent 的真实证据召回：**未运行，未测量**。冻结基线仍为 64/118 = 0.5424，不能用 A 或 B 替代。未测真实模型 token 成本或端到端延迟；fallback 命中可能增加返回内容及模型 token，未命中也会增加 SQL。每次隐式 literal 空结果最多追加一次 FTS 检索及命中后的文档标题查询；数据库连接级真实测试验证空结果额外 1 条 SQL、命中额外 2 条 SQL。无预算上限增加。

## 后续验证与预算建议

在用户单独授权后，先用冻结问题集分层选 6–10 题（含已有 retrieval 失败、原本成功和负样本），保留相同题目、语料、模型、10 次工具及 10 条证据上限，记录逐调用候选、fallback SQL、输入输出 token、引用核验、延迟和实际费用；同时对照旧实现和新实现，核查负样本拒答、成功样本退化、引用归属与强制作答。建议首轮设置总费用硬上限 1 元、每题 60,000 token 的既有上限及失败立即停机；具体价格应在运行前核对供应商当前价格，费用上限不是价格承诺。真实数据对照和护栏达标后再决定是否扩展至 90 题。
