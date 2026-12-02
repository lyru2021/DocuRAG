# DocuRAG P0-4 / M6-C 正式基线报告（自动指标已冻结 · 语义基线未冻结）

> **重要状态声明**：本次为 M6-B 90 题真实评估的**冻结归档与审核准备**。
> **人工语义审核尚未开始（0/90 已审核）**，因此语义质量指标为 `not_evaluated`，
> **不得宣称语义基线已完成冻结**。自动指标（检索/引用/回答弱代理/工程）已冻结，
> 但它们是弱代理，不等于语义正确率。语义基线待人审完成后经 `--recompute-from` 生成。

- 生成时间：2026-11-23T12:30:17.555731+00:00
- run_id：`aq-20261123-192908` · 模式：`real`（真实 DeepSeek 付费调用，已获批准）

## 1. 数据集版本

- 版本 `agent_quality_v2`，90 题，118 锚点，覆盖 67 篇论文
- `dataset_sha256`：`080d38b499b2408d6a498140d8643fe9947cae7c9cb02d60996dac8a8be8c04b`（manifest / 快照 / 题集重算 / 人审模板四处一致）

## 2. 代码及工作区指纹

- Git HEAD：`20ce209de67115d6870280385c575f7ed62ee7cc`（branch `main`）
- 未提交状态行：45；工作区差异指纹：`b2bb72d206fbfd86e440a61313e00c347ef501410a20a9eb848c753fca1428b0`
- **仅记录 HEAD 不等于完全可复现**：P0-4 全部改动未提交，工作区指纹与下列模块 sha 是复现的必要条件。

| 指标模块 | 冻结 sha256（前 16） | M6-C 复核 |
|---|---|---|
| `metrics_module_sha256` | `d44d26f4b2369cbd…` | ✅ MATCH |
| `diagnostics_module_sha256` | `04c9716feabbdac5…` | ✅ MATCH |
| `report_module_sha256` | `7b9d4604a678abf2…` | ✅ MATCH |
| `human_review_module_sha256` | `495348549e5e4241…` | ✅ MATCH |
- 快照结构版本 `snapshot_version=1`；报告生成器 `agent-quality-report/1`
- M6-C 未修改任何 M1–M5 指标代码 / Agent / Prompt / 检索 / 工具预算 / 数据集 / 锚点。

## 3. 数据库语料指纹

- 库 `docurag_dev`；文档行 127，去重 content_hash 107，chunks 18219
- documents 指纹：`4de55f401faeeafe1ea97e9285451b77c181a43bd5d82bcbb35cc7fb1ea93221`（M6-C 复核 MATCH）
- chunks 指纹：`4ff3dd65c5ec3a2f40a8f928280ce6c0068bcdef8b0e2848d5a377baa893b532`（M6-C 复核 MATCH）
- 67 篇目标文档逐篇 `document_id + title + filename + content_hash` 清单见 manifest。

## 4. Agent 配置和工具预算（冻结，未改动）

| 配置项 | 值 |
|---|---|
| `LLM_PROVIDER` | `deepseek` |
| `DEEPSEEK_MODEL` | `deepseek-flash` |
| `AGENT_MAX_TOOL_CALLS` | `10` |
| `AGENT_MAX_LLM_CALLS` | `8` |
| `AGENT_MAX_TOTAL_TOKENS` | `60000` |
| `LLM_MAX_RETRIES` | `3` |
| `DEEPSEEK_TIMEOUT_SECONDS` | `30.0` |
- 拒答判定器：58 markers / 300 字符窗口，指纹 `d3839b1e0a101ba8…`（未改动）
- 评估运行预算：`max_questions=90 / 2,500,000 tokens / 800 LLM 调用 / ¥10 估算费用阈值`（请求后检查，非严格实际费用上限）。

## 5. 真实模型运行统计

- Provider / Model：`deepseek` / `deepseek-flash`
- 执行：90/90 题，跳过 0；开始 2026-11-23T11:29:08+00:00 → 结束 2026-11-23T11:49:51+00:00
- LLM 调用 521；工具调用 1016 (success 851 / limit_exceeded 154 / error 9 / invalid 2)
- Token：input 1,373,559 / output 178,028 / total 1,551,587
- 估算费用 **¥3.815**（`estimate_only`，非 Provider 实际账单）
- 延迟：p50 12380ms / **p95 17599ms**（nearest-rank，不插值）
- 状态分布：`completed=8 / forced_answer=38 / partial_evidence=44`；工程失败 **0**

## 6. 自动评估指标（已冻结 · 弱代理）

| 层 | 指标 | 值 | 口径 |
|---|---|---|---|
| 检索 | micro recall | 0.542 | 64/118 锚点；63 题带锚点 |
| 检索 | evidence_hit_rate | 0.317 | 锚点全命中的题占比（macro） |
| 引用 | citation_validity | 0.852 | 651/764 claims |
| 引用 | 页码准确性 | 0.984 | 752/764 |
| 回答 | behavior_accuracy_auto | 0.904 | 弱代理，仅 answer/abstain 两类 |
| 回答 | abstention_rate_on_unanswerable | 0.696 | 弱代理，冻结 markers |
| 回答 | false_abstention_rate | 0.000 | 弱代理 |
| 回答 | answer_completeness | 0.515 | **字符串级弱代理，不代表语义完整** |
| 语义 | claim_support_rate | n/a | **只能人工标注**；本阶段 0/0 → None |

## 7. 人工审核结果

- **完成率：0/90（0%）**，`review_status` 全部 `unreviewed`。
- 语义质量指标：0 个可判定样本 → `rate=None (n/a)`；uncertain / not_applicable / 未审核全部保留，
  **未审核样本不计入任何正确/错误分母**。
- **自动指标与人工指标严格分表**：第 6 节是自动弱代理；人工语义指标待人审后单独生成，二者不可混读。
- 审核材料：`agent_quality_m6c_review_workbook.md`（90 题证据包）、`agent_quality_m6c_review_console.html`（交互审核台）、`agent_quality_aq-20261123-192908.human.csv`（90 行全空模板）、`agent_quality_m6c_citation_locator_sheet.csv`（引用来源偏差附表）。
- 四维度：Claim Support / Answer Completeness / Refusal Correctness / 引用来源与原文定位偏差。
- 五态：已确认正确(supported) / 已确认错误(unsupported) / 无法判断(uncertain) / 尚未审核(空) / 不适用(not_applicable)。
- **审核工作由人逐题完成，模型不代填任何 reviewed / supported 结论。**

## 8. 失败分层及代表样本

- 主失败层计数：`engineering=0 / retrieval=43 / citation=29 / semantic=0 / none=0 / not_evaluated=18`

- 选取规则：按 case_id 升序、失败原因代码升序排序后取前 5；不随机、不依赖输入顺序。
- 代表样本（≤5/层）：
  - `engineering`（0）：—
  - `retrieval`（43）：c1-001, c1-003, c1-004, c1-005, c1-006
  - `citation`（29）：c1-016, c1-019, c2-004, c3-007, c3-008
  - `semantic`（0）：—
  - `none`（0）：—
  - `not_evaluated`（18）：c1-002, c1-010, c1-014, c1-020, c2-001

## 9. 当前评估方法的局限性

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
- 快照把逐条 citation claim 明细压成计数，未保留每处引文的字符区间；证据包用 answer token 提取 + chunk 原文摘录重建定位，不等价于原审计明细。
- 自动拒答判定对「前提不成立」式正确拒答漏检（23 题预期拒答自动仅检出 16），冻结 markers 不改；行为正确性以人审 `refusal_correctness` 为准。
- `answer_completeness` 为字符串匹配弱代理；`citation_audit` 归一化匹配会放过小偏移（M6-A.1 已实证）。
- 证据原文为 DB chunks 摘录（前 320 字符），非 PDF 原页影像；页码来自入库映射。
- 语料含重复行 / 占位 / 中文乱码文档；覆盖率按 67 篇目标文档计。
- 费用为估算（estimate_only），¥10 是请求后检查的停止阈值，不是严格实际账单上限。

## 10. 后续对照实验计划（均需单独批准，本阶段不执行）

1. **人审闭环**：逐题填写 CSV → `--recompute-from <快照> --human-review <已填CSV>` 生成正式语义指标与二次失败分层，
   核对 run_id + dataset_sha256 双绑定、原始快照字节不变，届时才能宣称语义基线冻结。
2. **auto/human 一致率**：以人审 `refusal_correctness` 为真值，量化冻结拒答判定器的漏检/误判，作为诚实边界写进简历。
3. **工具预算 A/B**：以本快照（预算=10）为对照组，单独跑一次提高预算的对照实验，
   比较 forced_answer 占比、检索召回、成本；改动发生在测量之后，不污染本基线。
4. **引用逐字核验**：research 端点的 verification 列当前 0/0=n/a，需按 claim span 做人工抽样，
   量化「归一化匹配放过小偏移」的实际比例。

## 附：可复现性校验（M6-C 自动化，全部通过）

- 校验报告：`evaluation/results/agent_quality_m6c_validation.json`（`all_checks_passed=True`）
- 快照哈希双口径（务必固定口径复核）：
  - 文本归一化口径（M6-B 记录）：`f28a979a4ae3d30deb1fe42d54cca82112f9e41eee2be19a5c992162c37dd9ed`（M6-C 复核一致）
  - 原始字节口径：`00ed2cdbac5a3314ff38a921066a9a5f14d2ac5453d5346717595de61aff9d09`（文件含 CRLF 14006 处；两种算法是同一文件）
  - 本轮字节未变化：`True`
- 双绑定负例测试：篡改 run_id / dataset_sha256 均被 `load_review_csv` 拒绝。
- `recompute-from` 复用纯函数复核：不调 Provider、不重跑 Agent、不写快照。
- M6-A 冒烟快照保持未触碰；工作区未提交、未推送；本阶段零代码改动。
