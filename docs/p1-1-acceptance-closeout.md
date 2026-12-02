# P1-1 最终验收补齐：真实候选对照与付费验证准备

## 结论

**当前不能正式验收 P1-1。** 真实数据库候选对照中，Collector 新算法的总体锚点和文档覆盖上升，但存在旧算法可定位、新算法不再可定位的引用，并有一题锚点保留下降；这触及此前“正确引用不回归”的护栏。本轮遵照“保持现有代码”没有修复它，也没有调用付费模型。自动引用核验只检查定位与页码容差，不能代替人工判断事实正确；下述结果是足以要求进一步核查的回归信号，而非真实 Agent 已发生回归的证明。

## 一、实际数据库候选和 Collector 对照

脚本 `scripts/p11_collector_acceptance.py` 在 `docurag_dev` 使用既有只读连接和 REPEATABLE READ，以数据库实际检索获得候选：对每个目标文档先对 `the`、`model` 各做 literal top-5，随后对冻结 B-0 每个锚点的 A 原文查询做 literal top-5、B 关键词查询做 AND-FTS top-5。将这些结果按固定顺序组成若干 `search_chunks` 工具结果，再以 `collect_evidence(ranked=False)` 和默认算法在**相同候选**上比较；每次调用上限 5、池上限 10。广义词与 A 组锚点原文被人为选择以构造满池和已知答案上界，**不是模型自主选择的查询，不是 M6-B 历史调用重放，不能代表真实用户流量或 Agent 召回**。

固定候选快照 `evaluation/results/p11-acceptance/collector_candidates.json` 包含原文，仅保存在工作区；规范 JSON SHA256 `9f12ea2bb58ef44d71906728108b969d10529edd927b425e0d37790b353f8d13`。连续两次从数据库重取哈希相同；输入和预设算法确定时可重复。语料指纹：parsed documents 108、chunks 18,219、content_md5 `b2a411df4322553218b767db7ecc26eb`。这是 B-0 的指纹算法，不可直接与 M6-C 的 SHA256 指纹当作相同算法比较，尚不能证明完整语料与 M6-C 完全一致。逐题结果见 `evaluation/results/p11-acceptance/collector_comparison.json`。复现：

```bash
cd /path/to/DocuRAG
.venv/bin/python -m scripts.p11_collector_acceptance
```

| 指标 | 旧 Collector | 新 Collector |
|---|---:|---:|
| 63 题、118 个锚点条目保留 | 68/118 | 92/118 |
| 每题文档覆盖数之和 | 69 | 87 |
| 26 题单文档、至少两个不同锚点 chunk：全部保留 | 15/26 | 21/26 |
| 上述 26 题的锚点条目保留 | 38/52 | 47/52 |
| 与固定 M6-B 历史回答文字核验：可定位引用声明 | 200/566 | 237/566 |

46/63 题存在超过 10 个唯一候选，44 题选择集合发生变化，新池相对旧池共替换 124 条。锚点条目按冻结锚点逐条计数，相同 chunk 对应多个锚点时不擅自合并。锚点 `c1-001` 从 2/2 降为 1/2；`c1-011` 从 1/2 到 2/2，`c6-002` 两者均为 2/2，`c6-005` 从 0/2 到 1/2；跨论文 `c2-001`、`c2-004` 覆盖由 1 篇到 2 篇。

对同一个历史答案，分别用旧、新候选池调用现有 `audit_answer_citations`：49 处从不可定位变为可定位，**12 处从可定位变为不可定位**，涉及 10 题（`c1-001`、`c1-016`、`c1-018`、`c1-019`、`c2-005`、`c2-012`、`c3-001`、`c5-004`、`c6-005`、`c6-007`）。这些答案并非由本次构造的候选池生成，属于固定外部引用的压力检查；不能将这些数值称为真实 Agent Citation Validity。定位检查默认允许 1 页误差，既不证明引文语义正确，也不证明新模型会引用同一内容。

候选整体反序后，新算法所选**集合** 63/63 相同；46 个满池案例输出顺序也相同，但 17 个未满池案例的输出顺序随输入变化，因为当前算法有意保留未满池输入顺序。相同输入重复运行确定；“任意排列下输出顺序不变”并未满足。逐候选 IDs 可核验，没有观察到重复的 `(document_id, chunk_id)`；文档/页码的真实归属仍应在补充人工审核中抽查。

每题各运行 20 次，单进程 `process_time_ns` 测得 Collector CPU 中位数约旧 36.5 µs、新 161.1 µs；Python `tracemalloc` 循环峰值约旧 13,620 bytes、新 33,744 bytes（包括构建本轮 `ToolExecutionResult` 列表），样本受机器负载影响，不是服务端延迟或进程 RSS。检索次数在两组相同，CPU 计时不含数据库与网络。比较中包含未满池题，不能外推至生产吞吐。

## 二、回归和冻结

本轮重新执行 `APP_ENV=test AUTH_ENABLED=false ENV_FILE=.env.test LLM_PROVIDER=mock .venv/bin/python -m pytest -q --disable-warnings`：**964 passed、6 warnings**。数据库测试使用隔离的 `docurag_test`，未对生产数据库写入；未运行付费 provider。M6-B 快照 SHA256 `00ed2cdbac5a3314ff38a921066a9a5f14d2ac5453d5346717595de61aff9d09`，M6-C manifest `8861ace58903d175e4f278fc0d015dd3337ed1e523e6e5ee45b294770a36b6f0`，冻结题集文件 `bcea2a7973b84b9ba71fbb0dd2a638c9ccefdf0c87bd8f220ab6b4cd5fd75d36`，与上轮记录一致。本轮只新增验收脚本及结果文件，未修改应用代码、冻结文件、公共 API、预算、数据库 schema 或 FTS OR 默认值；未部署、提交、推送。

## 三、预选真实模型冒烟题和固定配置

选择以下 8 题，全部 `/agent/query`；题目、锚点及原有人工判断不修改。引用偏移指冻结快照中的自动 `page_mismatched`，正确拒答指冻结人工表的 `refusal_correctness=supported`，并非本轮新增人审。

| case_id | 预选理由，均来自冻结快照与人审 |
|---|---|
| c1-001 | 单篇事实、检索锚点不全；本轮 Collector 压力检查发现锚点下降和引用定位损失 |
| c1-003 | 单篇检索失败、证据池 10/10、历史部分引用未支持 |
| c1-008 | 单篇、证据池 10/10、历史 1 处引用页码偏移 |
| c1-016 | 单篇、证据池 10/10、两个不同锚点 chunk、本轮压力检查有引用损失 |
| c2-001 | 跨论文比较、证据池 10/10、历史引用全部可定位，用作正向护栏 |
| c2-004 | 跨论文、证据池 10/10、历史 1 处引用页码偏移 |
| c4-001 | 预期拒答且历史人工认定拒答正确、证据池 10/10 |
| c4-008 | 预期拒答且历史人工认定拒答正确、历史 completed、证据池未满 |

现有 CLI 不支持指定 case_id，只能按题集排序截取；因此 `scripts/p11_prepare_smoke_subset.py` 原样复制这 8 条到**独立派生文件** `evaluation/results/p11-acceptance/smoke_subset.json`，不改原题集。父题集规范哈希 `080d38b499b2408d6a498140d8643fe9947cae7c9cb02d60996dac8a8be8c04b`；子集规范哈希 `ff99421ab7c827379ffbc56d81fd16a61636096fafc12e204d2b10e85d9b466c`、文件字节 SHA256 `132ebe3d0a92995a2ba47f451b6795375803889e9bbbb31df09202480aab26fd`。子集有不同指纹，须以 case_id 和父指纹关联；不得冒称完整 90 题快照。免费 dry-run 已通过。

拟定模型 `deepseek-flash`、工具预算 10、模型主循环 8、每题 token 60,000、FTS OR 关闭、Collector 容量 10、原指标和评分脚本不变。需要在运行前复核全部锚点、语料完整指纹、账户实际提供的模型及接口。DeepSeek 官方说明 `deepseek-flash` 指向更新的 V4.1 Flash 系列而非固定历史权重；即使模型名相同，也不能假定与历史 M6-C 运行时模型相同：[DeepSeek 更新说明](https://api-docs.deepseek.com/updates/?release=releasing-the-full-suite-of-application-apis)；当前价格和服务时段也必须以[官方价格页](https://api-docs.deepseek.com/quick_start/pricing/)及实际账户为准。

### 拟执行命令（付费，尚未授权，也尚未执行）

以下使用现有工具，实际模型选择依赖环境变量，`--provider`/`--model` 仅是评估元数据，故两处必须一致。密钥应预先通过安全方式配置到环境，切勿放入命令历史。执行前还必须解决下一段的缺口：

```bash
cd /path/to/DocuRAG
.venv/bin/python -m scripts.p11_prepare_smoke_subset
LLM_PROVIDER=deepseek DEEPSEEK_MODEL=deepseek-flash \
AGENT_MAX_TOOL_CALLS=10 AGENT_MAX_LLM_CALLS=8 AGENT_MAX_TOTAL_TOKENS=60000 \
.venv/bin/python -m scripts.run_agent_quality_evaluation \
  --dataset evaluation/results/p11-acceptance/smoke_subset.json \
  --output-dir evaluation/results/p11-acceptance \
  --enable-paid-call --provider deepseek --model deepseek-flash \
  --max-questions 8 --budget-tokens 150000 --budget-llm-calls 48 \
  --delay-seconds 1
```

CLI 自动生成新的 `aq-YYYYMMDD-HHMMSS` run_id，须执行前核对输出文件不存在，不能覆盖旧运行。命令只设置累计 token 和调用次数**事后停止阈值**：守卫在每题结束后检查，单题或重试可能超额，不能称为严格费用或 token 硬上限。建议此次运行费用授权上限 ¥1，先按当时供应商单价、汇率、最坏输入/输出和重试估算；本命令没有可信的实时费用硬闸，不保证实际账单不超过 ¥1。`AGENT_MAX_LLM_CALLS=8` 为原主循环配置，既有 forced-answer 收尾与重试行为应单独计入上限风险。

停止条件：题集或锚点解析不一致、语料指纹变化、provider/model 与清单不一致、错误或异常、引用归属异常、预算阈值触及、任何非预期数据写入时立即停；暂停后先保存已产生的快照和计费记录。**当前 CLI 遇到单题工程异常会记录并继续，且预算只在题后检查，不会自动满足这些停止条件；缺少可靠 fail-fast 包装与费用控制时不应直接执行上面整批命令。** 当前标准 harness 也没有把总 SQL 次数及 trace 自动接入快照，因此仍需在另行授权的准备工作中补齐仅评估侧的只读计数和逐题导出，才能交付所需 SQL 对照；不能把现有输出冒充齐全。

要归因代码变化，还需先取得完整、可验证的整改前源码及依赖快照（本次旧 Collector `ranked=False` 仅还原该局部行为，不等于旧 Agent 全链路），在同一时段、同一数据库快照和 provider/model 下成对交错执行，记录独立 run_id、代码哈希和语料哈希。若模型或语料漂移，历史 M6-C 仅作背景。逐题输出 Agent Evidence Recall、Citation Validity、answer/abstain 行为、人工完整性、forced_answer、LLM/SQL/工具次数、token、均值/P95 延迟及工程失败；8 题的 P95 和任何质量差异只能作为烟雾测试与方向性信息，不证明总体改善。人工评价必须独立记录，不修改原人审。

## 四、收尾与 P1-2 衔接

阻塞项：核查并解决上述引用和锚点保留回归；补足真实候选下的引用语义核查；如要以真实模型结果完成验收，还需用户单独授权，且要具备同环境对照、SQL 遥测与可执行的预算/异常停止机制。重复请求不缓存、未满池输入顺序变化、有限样本/缺少历史候选与额外 CPU 是明确保留的限制；这些是否可接受应在引用护栏解决后再决定。

P1-2 应等待 P1-1 护栏通过；可提前准备独立的评估与 trace 设计，但本轮不启动 P1-2、不扩展生产功能。
