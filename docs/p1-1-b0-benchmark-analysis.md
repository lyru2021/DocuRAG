# P1-1 / B-0 正式基准结果分析（只读）

> 生成时间：2026-11-25
> 数据来源：`evaluation/results/agent_quality_b0_20261124-wsl1.{rows,report,manifest}.json` + `agent_quality_b0_20261124-wsl1.report.md`
> 分析方式：纯读文件 + 独立复算；**未连接数据库、未修改代码、未调用模型、未修改冻结基线、未提交未推送**。
> 本文件是本轮**唯一新增文件**。

---

## 0. 产物一致性核查

| 项 | 值 |
|---|---|
| run_id | `20261124-wsl1` |
| 实测行数 | 1062 = 354 条固定查询 × 3 模式 |
| 每组 / 每模式 | A/B/C 各 354 行；每个 `(group, mode)` 恰好 118 行 |
| 工程错误 | `error_type` 全 `None`（0/1062）；`pool_full` 全 `False` |
| SQL 次数 | 1416 = literal 354 + fts 354 + hybrid 708（hybrid 每次 2 条 SQL） |
| 指纹 | `query_set_sha256=566379ee…`、`dataset_sha256=080d38b4…` 在 report / 查询集 / manifest 三处一致 |
| 冻结快照 | `00ed2cdbac5a3314…`（M6-B 字节口径）未变 |
| 版本 | `b0-v1` / 354 查询 / 118 锚点 / 63 cases-with-anchors |
| 复算校验 | 从 rows 独立重算 Recall@5/@10/@20 共 27 项，与 report **逐项相等（mismatch=0）** |

### 0.1 发现的两个产物缺陷（只报告，本轮不修）

1. **report 内部状态自相矛盾**：`report.json` 中 `groups.{A,B,C}.status` 仍是 `awaiting_benchmark_data`（`empty_report()` 骨架初始化后未更新），而 9 个 `modes.*.status` 均为 `measured`。数字不受影响，但状态字段不可作为交付凭证。
2. **manifest 被 `--from-rows` 覆盖**：当前 `manifest.json` 为
   `from_rows_recompute=true`、`database="n/a (recompute)"`、`read_only_enforced=false`、`sql_guard_enforced=false`。
   即**当前 manifest 已无法证明实跑时两层只读守卫启用**；实跑那次生成的 manifest（应为 `read_only_enforced=true` / `database=docurag_dev`）被最后一步重算覆盖。
   `rows.json` 仍是实跑原始行、report 与 rows 一致，但"实跑环境审计记录"已丢失。
   后续对照实验须**用不同 `--run-id` 分离实跑与 recompute**，避免再次覆盖。

---

## 1. 完整 A/B/C × literal/fts/hybrid 指标表

`R@k` = 目标 chunk 进入 `ranked_chunk_ids[:k]` 的比例；`候选命中率` = 目标进入 `candidate_chunk_ids` 的比例；
`无关比` 是报告里的 `irrelevant_result_ratio`（`1 - 命中数/返回数` 的均值代理，**不是人工标注精确率**）；
`空结果率`/`差 R20−R5` 为本次从 rows 独立复算；`rank 中位` 只统计命中者（缺失不计入）。

| 组 / 模式 | R@5 | R@10 | R@20 | 候选命中率 | R20−R5 | rank 中位 | P50 (ms) | P95 (ms) | 无关比 | 空结果率 | SQL 次数 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| A / literal | **1.0000** | 1.0000 | 1.0000 | 1.0000 | 0.0000 | 1 | 2.7432 | 7.6240 | 0.0661 | 0.0000 | 118 |
| A / fts | 0.9492 | 0.9661 | 0.9661 | 0.9661 | 0.0169 | 1 | 5.2475 | 10.6836 | 0.1431 | 0.0339 | 118 |
| A / hybrid | **1.0000** | 1.0000 | 1.0000 | 1.0000 | 0.0000 | 1 | 7.0597 | 13.5888 | 0.1383 | 0.0000 | 236 |
| B / literal | 0.1610 | 0.1610 | 0.1610 | 0.1610 | 0.0000 | 1 | 1.6397 | 3.1907 | 0.2895 | 0.8390 | 118 |
| B / fts | 0.9153 | 0.9492 | 0.9661 | 0.9661 | 0.0508 | 1 | 4.3200 | 9.7268 | 0.2135 | 0.0339 | 118 |
| B / hybrid | **0.9322** | 0.9661 | 0.9746 | 0.9746 | 0.0424 | 1 | 5.8150 | 11.0651 | 0.2295 | 0.0254 | 236 |
| C / literal | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | n/a | 1.3647 | 2.6603 | `None` | 1.0000 | 118 |
| C / fts | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | n/a | 4.2165 | 9.1701 | `None` | 1.0000 | 118 |
| C / hybrid | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | n/a | 5.4568 | 11.4819 | `None` | 1.0000 | 236 |

> **A 组是锚点原文逐字查询的上界，不是真实用户查询能力，不得据此宣称检索质量。**
> 三种模式在所有命中场景下的 `rank 中位` 都是 1 —— 目标一旦进候选，几乎总排第一。

---

## 2. B/C 主要失败类型统计

### 2.1 失败分层（从 rows 独立复算，`ranked` 上限 20）

| 组 / 模式 | hit@5 | 进候选但 rank 6–20（被 top-5 截断） | 进候选但被 top-20 融合挤掉 | **从未进候选** | 候选池全空 |
|---|---|---|---|---|---|
| A / literal | 118 (100%) | 0 | 0 | 0 | 0 |
| A / fts | 112 (94.92%) | 2 (1.69%) | 0 | 4 (3.39%) | 4 |
| A / hybrid | 118 (100%) | 0 | 0 | 0 | 0 |
| B / literal | 19 (16.10%) | 0 | 0 | **99 (83.90%)** | 99 |
| B / fts | 108 (91.53%) | **6 (5.08%)** | 0 | 4 (3.39%) | 4 |
| B / hybrid | 110 (93.22%) | **5 (4.24%)** | 0 | 3 (2.54%) | 3 |
| C / literal | 0 | 0 | 0 | **118 (100%)** | **118** |
| C / fts | 0 | 0 | 0 | **118 (100%)** | **118** |
| C / hybrid | 0 | 0 | 0 | **118 (100%)** | **118** |

- `进候选但被 top-20 融合挤掉` **全部为 0**：hybrid 的候选池最大 33 条、`ranked` 截断到 20，但没有一条目标因此丢失。
  报告里 `failure_layers.ranking=0` 是**度量设计（k=20 且一次取足 20 条候选）的必然结果**，不能读作"排序没有问题"；
  但用户关心的"进候选但被 top-5 截断"确实存在，且只能从 rows 单独算。
- **B 组可回收的 top-5 上限仅 5.08%（6 条）/ 4.24%（5 条）**，这是排序/多样性类优化的天花板。
- **C 组是"SQL 返回 0 行"**，不是"返回了结果但没排上"。

### 2.2 Recall@20 与 Recall@5 的差距

| 组 / 模式 | R@20 − R@5 | 构成 |
|---|---|---|
| A / fts | +0.0169 | 2 条落在 rank 6–10 |
| B / fts | +0.0508 | 4 条 rank 6–10 + 2 条 rank 11–20 |
| B / hybrid | +0.0424 | 4 条 rank 6–10 + 1 条 rank 11–20 |
| 其余 6 组 | 0.0000 | 无截断或全 0 |

差距全部来自 rank 6–20，**没有任何一条来自融合后 top-20 截断**。

### 2.3 literal / fts / hybrid 的互补性（按 `case_id + anchor_index` 对齐）

| 组 | hit@5 (lit / fts / hyb) | 任一命中 | 三者皆失 | 独有命中 (lit / fts / hyb) | hybrid 相对 fts |
|---|---|---|---|---|---|
| A | 118 / 112 / 118 | 118 (100%) | 0 | 0 / 0 / 0 | 净增 6、回退 0 |
| B | 19 / 108 / 110 | 110 (93.22%) | 8 (6.78%) | **0 / 0 / 0** | 净增 2、回退 0 |
| C | 0 / 0 / 0 | 0 | 118 (100%) | 0 / 0 / 0 | 0 |

- A 组 hybrid 把 fts 的 4 个零候选 + 2 个 rank 6–10 全部救回（靠 literal 路 + RRF）。
- B 组 **三种模式没有任何独有命中**：hybrid 在 hit@5 口径下是 fts 的超集。说明融合策略本身工作正常，
  瓶颈不在 RRF，而在**单路查询表达式**。
- B 组"三者皆失 8 条"= hybrid 的 3 条 never + 5 条 rank 6–20，与失败分层一致。

### 2.4 模式退化

| 现象 | 数据 | 判定 |
|---|---|---|
| B/literal 严重退化 | 83.90% 查询零结果，R@5 仅 0.1610 | 整串 `ILIKE '%多词串%'` 对多词查询几乎无能 |
| C 组三模式全退化 | 118/118 候选池全空、结果全空 | 查询表达式未产生任何匹配（见 2.5） |
| A/fts 退化 4 条 | `c1-004:a0:A`、`c1-004:a1:A`、`c2-003:a1:A`、`c1-011:a0:A`，`fts候选数=0` | literal / hybrid 均命中；属锚点文本特性（连字符 / 停用词 / `websearch_to_tsquery` 语法） |
| B/fts 退化 4 条 | 与 A/fts **同一批锚点**（仅组后缀不同） | 与查询组无关，进一步确认是 FTS 查询构造问题 |
| hybrid 回退 | A/B/C 三组 hybrid 相对 fts **回退均为 0** | RRF 未引入负面效果 |

其中 `c1-004:a1:B` 的 literal@20=True、hybrid@20=True 而 `fts_cand=0`，是"literal 路救回 fts 零候选"的直接样本。

延迟侧：hybrid ≈ literal + fts（约 2× SQL），P95 最高 13.59 ms；**绝对量级很小，性能不是当前瓶颈**。

### 2.5 候选集合 vs 数据库理论可检索全集（关键边界）

- 本基准的"候选池"是 `candidate_limit=20` 截断后的 SQL 返回集，**不是数据库中所有可能匹配的行**。
- C 组"返回 0 行"的含义是：`ILIKE` 整串语义 / `websearch_to_tsquery` 多词 **AND** 语义**没有产生任何匹配**，
  **不等于数据库里没有目标 chunk**。
- 反证：A 组（锚点原文上界）**118/118 逐字命中**、且 p2+ 15/15 全部命中 —— 这 118 个目标 chunk 都在库里且可被检索到。
- 因此 **top-20 未命中必须归因为"查询表达式 / 匹配语义"，不能归因为"数据库无法检索"，也不能归因为"深页取不到"**。
- C 组查询词形态：8 词占 113/118（中位 8、最大 8），例如
  `method describe architecture what does combine transformer pooling`；
  B 组中位 5 词（分布 1–8）。词数越多，`websearch_to_tsquery` 的 AND 约束越难同时满足，8 词同现概率趋近 0。

---

## 3. 深页证据排序分析

页码来自冻结查询集的 `expected_page`：p1 = 103 个锚点、p2–3 = 9 个、p4+ = 6 个（合计 118，与阶段 A 的 103 / 15 划分一致）。

| 页码桶 | n | A/literal R@5 | A/fts R@5 | B/literal R@5 | B/fts R@5 / R@20 | B/hybrid R@5 / R@20 | 命中 rank 中位 |
|---|---|---|---|---|---|---|---|
| p1 | 103 | 1.0000 | 0.9417 | 0.1748 | 0.9223 / 0.9612 | 0.9417 / 0.9709 | 1 |
| p2–3 | 9 | 1.0000 | 1.0000 | 0.1111 | 1.0000 / 1.0000 | 1.0000 / 1.0000 | 1 |
| p4+ | 6 | 1.0000 | 1.0000 | 0.0000 | 0.6667 / **1.0000** | 0.6667 / **1.0000** | 1 |

**p2+ 汇总（阶段 A 快照结论为 `0/15`）：**

| 组 / 模式 | n | R@5 | R@20 |
|---|---|---|---|
| A / literal、fts、hybrid | 15 | **1.0000** | 1.0000 |
| B / literal | 15 | 0.0667 | 0.0667 |
| B / fts | 15 | 0.8667 | **1.0000** |
| B / hybrid | 15 | 0.8667 | **1.0000** |
| C / 全部 | 15 | 0.0000 | 0.0000 |

结论：

1. **不存在"深页证据普遍排名靠后"**。所有命中场景的 rank 中位均为 1；p4+ 的 2 个 R@5 缺口只是落在 rank 6–20（R@20 已 100%）。
2. **阶段 A 的 `p2+ 0/15` 需要重新解读**：它不是"数据库取不到深页"或"深页排序靠后"，
   而是 **Agent 层现象** —— 模型自选查询词 + 默认 `literal` 模式 + `limit=5` + `collect_evidence(max_evidence=10)` 预算挤压共同造成。
   离线基准在已知目标文档、固定查询、top-20 的条件下，A 组深页 15/15 全部命中且排第 1。
3. 这**直接削弱了 B-1（页内多样性）的前提**：B-1 针对的是"top-5 被第 1 页垄断"，
   但实测显示深页目标一旦进候选就排第 1，且排序类优化的可回收上限只有约 5%。

---

## 4. 优化方案决策

### 4.1 B-1 结果页内多样性（`row_number() over (partition by document_id, page_start)`，单页最多 2 条）

| 维度 | 内容 |
|---|---|
| 能解决的失败类型 | 进候选但 rank 6–20 的 top-5 截断：B/fts 6 条、B/hybrid 5 条、p4+ 2 条 |
| 预计影响范围 | **上限 +5.08% R@5（B/fts）**；A/literal 已 100% 无空间；C 组零结果不受影响；对 99 条 B/literal 与 118 条 C 组 never **完全无效** |
| 可能导致的回归 | 稀释同页高密度相关内容；改变既有排序契约；hybrid 的 RRF 输入序列随之变化；`irrelevant_result_ratio` 可能上升 |
| 需要新增的测试 | `tests/test_chunk_search_repository.py` 页分流顺序断言、`tests/test_search_hybrid_orchestrator.py` RRF 输入回归、B-0 固定查询集前后对照 |
| SQL 性能影响 | 增加窗口函数 + 子查询排序（按 `document_id, page_start`）；18,219 chunk 规模下成本上升，仍可走 `ix_chunks_document_id` |
| 是否改变检索语义 | **改变**（从"相关度 / 文档顺序"变为"页内配额"） |
| 数据判定 | **前提被 §3 削弱，收益上限最小，不推荐** |

### 4.2 B-2 FTS 查询从 AND 改为 OR（推荐）

| 维度 | 内容 |
|---|---|
| 能解决的失败类型 | C 组 118/118 候选全空（多词 AND 零命中）、A/fts 与 B/fts 各 4 条 `fts候选数=0`、以及所有"多词查询缺一词即 0 行"的失败 |
| 预计影响范围 | 直接覆盖 C 组全部 118 条 + 8 条 fts 空候选；间接影响所有走 fts / hybrid 的查询。B 组现有 0.9153 R@5 是**下限保护对象**，不是收益来源 |
| 可能导致的回归 | 候选变宽、噪声上升（B/fts `irrelevant_result_ratio` 0.2135 可能升高）；`ts_rank` 对短 chunk 有偏；高区分度词与通用词在 OR 下等权；A/fts 的 4 条零候选不一定能被救回（若源于词法而非 AND） |
| 需要新增的测试 | `test_chunk_search_repository.py`：OR 表达式构造单测（连字符、引号短语、`-` 负号、停用词、空词、转义 `'`）；`test_b0_retrieval_db.py`：8 词查询返回非空的真实 SQL 回归；B-0 前后对照全部指标 + 护栏 |
| SQL 性能影响 | 迁移 `e43972c76294` 已建 `ix_chunks_content_fts USING GIN (to_tsvector('simple'::regconfig, content))`，**表达式与仓库里的 `to_tsvector('simple', Chunk.content)` 完全一致 → OR 化后索引仍可用**；代价是匹配行数增加导致 `ts_rank` 计算与排序行数增加，P50 可能从 4.32 ms 上升，但不会退化成全表扫描 |
| 是否改变检索语义 | **部分改变**（布尔约束 AND → OR；仍是关键词相关度检索，不改 `to_tsvector` / `ts_rank` / 排序函数族 / 表结构） |
| 数据判定 | **覆盖最大的已观测失败类，索引可用、语义改动最小、回归面可测 → 推荐** |

### 4.3 B-3 `literal` 词级 OR 降级（整串 ILIKE → 按词 OR + 命中词数排序）

| 维度 | 内容 |
|---|---|
| 能解决的失败类型 | B/literal 99 条 never（83.90%）、C/literal 118 条 never |
| 预计影响范围 | 潜力最大（B/literal 可能大幅上升），但只作用于 literal 单路 |
| 可能导致的回归 | 语义变化最大；`ILIKE '%word%'` 多词 OR 噪声大；"命中词数排序"需要新增计分，与现有 `score=1.0` 常量契约冲突；hybrid 的 literal 路输出全变 |
| 需要新增的测试 | 词级 OR 的转义 / 停用词 / 词序 / 命中词数排序单测；`test_search_hybrid_router.py` literal 路全量回归；B-0 前后对照 |
| SQL 性能影响 | **三者中最差**：多个 `ILIKE` OR + 计分排序，无法复用 fts 的 GIN 索引；`ix_chunks_content_trgm` 会被多词放大成多次索引扫描 |
| 是否改变检索语义 | **完全改变**（literal 从"精确子串"变成"近似全文检索"） |
| 数据判定 | 与 B-2 解决同类失败（多词无匹配）但代价更大；且 §2.3 显示 **B 组 literal 独有命中 = 0**，hybrid 已把 literal 的全部收益吃掉 —— 改 literal 不划算 |

### 4.4 第四方案：默认检索模式从 `literal` 切到 `fts` / `hybrid`（提出，但不作为本轮推荐）

- **数据依据**：B 组 literal 0.1610 vs fts 0.9153 / hybrid 0.9322；真实 Agent 若以默认 `literal` + 模型生成的多词查询检索，召回必然塌方。
- **为什么它可能更贴近根因**：阶段 A 的 43 道 retrieval 主失败题，很主要是"默认 mode 选错"，改 SQL 表达式只是补救。
- **为什么本轮不推荐它**：
  1. M6-B 快照的 `AgentToolRecord` **没有 `mode` 字段**（阶段 A 观测缺口 ③），**无法确认真实 Agent 到底用了哪个 mode**，收益无法量化；
  2. 它改的是 Agent / 路由层行为而非 SQL，属于不同层，需单独批准；
  3. B-0 的 C 组是人工构造查询，不是真实模型查询，不能替代真实 Agent 评估；
  4. 本轮禁止调用模型，无法先补遥测再验证。
- **定位**：第二轮候选。先用 B-0 已备好的最小遥测（默认关闭）跑一次**小样本真实 Agent**评估，确认 `mode` 分布后再决策。

### 4.5 最终推荐：**B-2（FTS AND → OR）**

理由：

1. 覆盖最大的已观测失败类（C 组 118 条零结果 + 8 条 fts 零候选），而 B-1 上限仅 ~5%、B-3 与 B-2 重复。
2. GIN 表达式索引完全复用，SQL 代价可控（无全表扫描退化）。
3. 只放宽布尔约束，不动 `to_tsvector` / `ts_rank` / 表结构 / `limit` / API 字段，是三者中语义改动最小的。
4. 回归面明确且可用现有 `irrelevant_result_ratio` + 空结果率 + P95 + 固定查询集量化。
5. B-1 的前提被 §3 深页数据削弱；B-3 的收益已被 hybrid 融合覆盖（literal 独有命中 = 0）。

**必须同时声明的边界**：

- B-2 主要解决"0 行"问题。C 组 OR 化后能返回候选，但查询词是题干元词，与目标 chunk 词汇重合度低，
  **目标 chunk 未必进 top-5，Recall 提升幅度未知，不得预先承诺**。
- 本基准离线、不调用 LLM、`document_id` 固定为锚点所属文档（上界），**不得据此宣称 Agent 质量提升**。
- PostgreSQL Retrieval Recall 与 M6-B 的 `0.5424`（Agent Collected Evidence Recall）分母不同，禁止混用。

---

## 5. 对应的最小修改方案（B-2，供批准后执行；本轮不实施）

**范围**：只改 `app/services/chunk_search_repository.py` 的 fts 分支一处。
不动 literal 分支、不动 `hybrid` / RRF、不动 `SearchChunksArgs.limit`（1..5）、不动工具预算、不动任何 API 返回字段、不新增迁移或索引。

1. 新增纯函数 `_build_or_tsquery_terms(query: str) -> str`：
   按与 `b0_queries._WORD` 同款词法（`[a-z][a-z0-9-]{2,}`）切词、去功能词、保序去重、转义 `'`、以 `|` 连接；
   引号短语 / `-` 负号 / 空词表需明确降级策略（首轮可沿用 `websearch_to_tsquery` 兜底）。
2. fts 分支把 `func.websearch_to_tsquery("simple", query)` 换成 `func.to_tsquery("simple", or_expr)`；
   `to_tsvector('simple', Chunk.content)`、`ts_rank`、`@@`、`ORDER BY score.desc(), document_id, chunk_index, id` **全部保持不变**
   —— 这是保证 GIN 索引表达式不变的关键。
3. **加开关**：新增 `fts_or_enabled`（默认 `False`）。默认行为与现在完全一致，B-0 冻结结果可复现；
   只有显式开启才走 OR。这是前后对照实验的前提，也是回滚手段。
4. **首轮不做"覆盖度排序"**：先用纯 OR + 现有 `ts_rank`，把自变量降到 1 个；
   覆盖度排序留到对照数据出来后再单独评估，避免叠加改动导致归因不清。
5. 测试先行：`test_chunk_search_repository.py` 纯单测（表达式构造）+ `test_b0_retrieval_db.py` 真实 SQL 回归，先失败后实现。

---

## 6. 优化前后对照实验设计

**冻结不变项**：同一查询集 `b0-v1` / 354 条 / `query_set_sha256=566379ee…`；同一 `document_id` 绑定；
同一 `candidate_limit=20`；同一 top-k `[5,10,20]`；同一 `docurag_dev` 只读连接；同一 A/B/C 分组隔离。

| 项 | 设计 |
|---|---|
| 两组 | `baseline`（`fts_or_enabled=False`，即现有 `websearch_to_tsquery`，**可直接复用本次 1062 行**）<br>`treatment`（`fts_or_enabled=True`，新 OR 表达式） |
| 产物隔离 | 各自独立 `--run-id`，产出独立 `rows/report/manifest`；**实跑 manifest 与 `--from-rows` recompute 用不同 run-id，避免 §0.1 的覆盖问题** |
| 主指标 | A/B/C × fts/hybrid 的 Recall@5/@10/@20、candidate_hit_rate、全锚点命中率 |
| 护栏指标 | `irrelevant_result_ratio`、`target_rank_median`、空结果率、P50/P95 elapsed_ms、SQL 次数 |
| 不变式断言 | A/literal 仍 1.0000、A/hybrid 仍 1.0000（证明未误改 literal 与融合）；`query_set_sha256` 与 M6-B 快照 `00ed2cdb…` 未变；0 error；`pool_full` 全 False |
| 复算一致性 | `--from-rows` 重算的 report 与实跑 report 完全一致 |

**先定后跑的判定阈值（避免事后挑数）**：

- 通过：C 组 fts/hybrid 空结果率从 100% 显著下降
  **且** B/fts R@5 不下降（≥ 0.9153）
  **且** `irrelevant_result_ratio` 上升 ≤ 0.10 绝对值
  **且** P95 延迟 ≤ 基线 2 倍
  **且** A 组不变式全部成立。
- 回滚：任一护栏破线即关闭 `fts_or_enabled`，不合并改动。

**不做**：不重跑 90 题付费评估、不改冻结基线、不提交、不推送。

---

## 7. 交付项对照

| # | 用户要求 | 本文件位置 |
|---|---|---|
| 1 | 完整 A/B/C × literal/fts/hybrid 指标表 | §1 |
| 2 | B/C 主要失败类型统计 | §2（含互补性、退化、候选集合边界） |
| 3 | 深页证据排序分析 | §3 |
| 4 | 最值得优先实施的一项优化 | §4.5（B-2） |
| 5 | 对应的最小修改方案 | §5 |
| 6 | 优化前后对照实验设计 | §6 |

---

**本轮到此停止，等待确认。** 未修改任何代码，未连接数据库，未调用模型，未修改冻结基线，未提交或推送。
