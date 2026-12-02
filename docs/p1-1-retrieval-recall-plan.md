# P1-1 非 Embedding 检索召回优化：阶段 A 审计 + 阶段 B 方案

> 状态：**只读审计完成，方案待批准。未修改任何代码、未连接数据库、未调用模型、未提交。**
> 基线：M6-B 冻结快照 `aq-20261123-192908`（64/118 锚点命中，Evidence Micro Recall 54.2%，43 题 retrieval 主失败）。
> 本文件只回答"失败发生在哪、能观测到什么、最小改哪里"，不做实现。

---

## 1. 审计对象：检索链路的真实结构

| 层 | 文件 | 关键事实（代码事实，非推测） |
|---|---|---|
| 工具注册 | `app/agent/paper_tools.py` | 三个白名单工具；`search_chunks` 支持 `literal` / `fts` / `hybrid`；`hybrid` 在内部走同一个 `SearchOrchestrator`，对模型仍算 1 次调用 |
| 工具参数 | `app/agent/tool_schemas.py` | `mode` **默认 `literal`**；`limit` 默认 **5**、上限 **5**；`query` 上限 300 字符 |
| 路由 | `app/services/search_router.py` | `auto` 策略：查询含中文 → 只走 `literal`；否则只走 `fts`；**`hybrid` 仅在显式 strategy 时启用** |
| literal | `app/services/chunk_search_repository.py` | `content ILIKE '%<整串查询>%'`；排序 `document_id ASC, chunk_index ASC, id ASC` |
| fts | 同上 | `to_tsvector('simple', content)` + `websearch_to_tsquery('simple', query)` + `ts_rank` 降序 |
| 融合 | `app/services/rrf_fusion.py` | RRF `k=60`；去重键 `(chunk, document_id, chunk_id)`；同 Rerriever 内重复不重复计分 |
| 编排 | `app/services/search_orchestrator.py` | 每路独立 SAVEPOINT；单路失败只降级该路；两路成功才 RRF |
| 索引 | `alembic/.../e43972c76294` | `GIN (to_tsvector('simple', content))` 与查询表达式**一致**，FTS 可用索引；另有 `pg_trgm` GIN 支撑 `ILIKE` |
| 检索规划 | `app/agent/research_planner.py` | 确定性规划只服务 `/agent/research`：单个泛化词（`dataset`/`evaluation`/`results`/`model`/`detection`…）+ `mode=literal` + `document_id=目标文档` + `limit=5` |
| **评测走的路径** | `app/api/agent.py` → `ResearchAgent` | `/agent/query` **不使用** `research_planner`，检索词完全由模型现场生成；工具预算 `AGENT_MAX_TOOL_CALLS=10` |
| 证据池 | `app/agent/evidence.py` | `collect_evidence(max_evidence=10)`：**硬上限 10 条，先到先得，满即返回** |
| 切分 | `app/services/text_chunker.py` | `chunk_size=300` 字符、`overlap=50`（步长 250），按字符窗口滑动 |

由此得到三个直接结论：

1. 评测链路的检索形态是「模型自选词 + 默认 literal 子串匹配 + 每次最多 5 条 + 证据池最多 10 条 + 工具预算 10 次」。
2. `literal` 的排序键是 `chunk_index`，即**文档顺序**：同一文档命中超过 5 处时，返回的永远是**最靠前的 5 个匹配块**。
3. `limit` 在工具层被硬压在 5，仓储层虽允许 100，Agent 路径拿不到。

---

## 2. 43 题归因结果（可从快照复算）

复算规则：有锚点的题（63 道）中 `hit < anchor_total` 的题 = **43 道**，与冻结报告 `counts_by_primary.retrieval=43` 完全一致。锚点合计 118、命中 64、未命中 54。

### 2.1 未命中锚点的可观测归类

| 类别 | 含义 | 数量 | 占未命中 |
|---|---|---|---|
| **C：文档已检索、chunk 缺失** | 该锚点的文档确实出现在证据里，但该 chunk 本身没进过证据池 | **47** | 87.0% |
| **E：只到更早的页** | 该文档出现了，但证据里最大页码 < 锚点页码 | 5 | 9.3% |
| **D：文档完全未出现** | 整篇文档从未进入证据（仅 `c6-004`，2 个锚点） | 2 | 3.7% |

> 说明：C 类针对第 1 页锚点几乎等价于「文档被搜到了、具体句块没被搜到」，不构成"深度不足"的证据；它证明的是**失败发生在文档内部 chunk 级**，不是文档发现层。

### 2.2 页码分布（本阶段最强的单点结论）

| 锚点所在页 | 锚点数 | 命中 | 召回 |
|---|---|---|---|
| **p1** | 103 | 64 | **62.1%** |
| **p2** | 5 | 0 | **0%** |
| **p3–5** | 6 | 0 | **0%** |
| **p6+** | 4 | 0 | **0%** |
| 合计 | 118 | 64 | 54.2% |

**64 个命中锚点全部落在第 1 页；15 个第 2 页及以后的锚点全部未命中。**
但证据池里并不缺深页内容（证据页分布覆盖 p1–p33，p4+ 有 237 条记录），所以不是"深页取不到"，而是**具体到那个 chunk 时，它从不进入 top-5**。两种机制都能解释这一形态：`literal` 的文档顺序截断，以及查询词本身只匹配到前几页的通用区域。

### 2.3 预算、证据池与停止行为

| 观测 | 数值 | 占 43 题 |
|---|---|---|
| 至少 1 次 `limit_exceeded` | 33 题（共 77 次） | 76.7% |
| 证据池正好 10 条（被截断） | 26 题 | 60.5% |
| 终态 `forced_answer`（预算耗尽收尾） | 22 题 | 51.2% |
| 终态 `partial_evidence`（引用核验降级） | 17 题 | 39.5% |
| 终态 `completed` 但锚点不全（**早停**） | 4 题 | 9.3% |

早停 4 题：`c1-007`（1/2，3 条证据）、`c1-017`（1/2，6 条）、`c2-008`（0/2，10 条）、`c4-015`（0/1，7 条）。这 4 题的"检索失败"实质是**模型判断证据已足够就收尾**，不是数据库取不到。

### 2.4 按题型

| category | 有锚点题数 | 锚点 | 命中 | 召回 |
|---|---|---|---|---|
| prompt_injection | 3 | 3 | 3 | 100% |
| single_paper_fact | 20 | 39 | 23 | 59.0% |
| conflicting_evidence | 8 | 16 | 9 | 56.2% |
| multi_hop | 7 | 13 | 7 | 53.8% |
| cross_paper_comparison | 12 | 24 | 12 | 50.0% |
| multi_field | 11 | 20 | 10 | 50.0% |
| unanswerable | 2 | 3 | 0 | 0.0% |

`unanswerable` 的 3 个锚点是"前提不成立的佐证"，未命中不影响拒答正确性——**这 2 题计入 retrieval 主失败属于指标口径的溢出**，冻结报告已注明分层只看锚点与引用，不看语义结论。

---

## 3. 观测缺口（必须先说清，否则后面的归因就是编的）

冻结快照的 `tool_calls` 每条只有 `name / status / elapsed_ms / error_type` 四个字段（`app/api/agent.py` 的 `AgentToolRecord`）。**没有**：查询词、`mode`、`document_id`、`limit`、单次返回条数、返回的 chunk id。`paper_tools.py` 里也明确写了"不记录查询词或正文"，这是既定设计，不是漏记。

因此，用户要求的七分类中：

| 要求的原因 | 能否从现有快照判定 |
|---|---|
| 1 Query Planning（检索词不适配） | **不能**。无查询词，无法判断模型问了什么 |
| 2 Retrieval Candidate（SQL 没返回） | **不能与 3 分离**。只知道 chunk 没进证据池 |
| 3 Ranking（超 top-k） | **不能与 2 分离**。需要单次调用的返回列表 |
| 4 Budget（预算耗尽） | **能**。`limit_exceeded` + 终态可判定 |
| 5 Parsing / Chunking | **基本能排除"锚点被切断"**：118 个锚点全部解析成功，说明每个锚点文本都完整落在单个 chunk 内；但"锚点句与它的表格/图注被切散"无法验证（缺 chunk 正文） |
| 6 Anchor / Corpus 版本不一致 | **能排除**：118/118 解析成功，`dataset_sha256` 与冻结记录一致 |
| 7 Unknown | 47 个 C 类只能落在"2 或 3 或 1"，未细分 |

**结论：现有遥测只支持到「文档内 chunk 级缺失」这一层。**任何把 C 类进一步判成 Candidate 或 Ranking 的说法，都需要新遥测或离线复放，我不会替它编理由。

另一个口径问题：`collect_evidence` 上限 10 条，意味着 `Evidence Recall` 的分母虽然是 118 个锚点，**分子被一个 10 条的证据池压着**。26/43 题池子已满，这类题的"未命中"至少部分来自池截断而非 SQL 未返回。这不是要改分数，而是说明：**本指标的 54.2% 是「Agent 收集到的锚点比例」，不是「数据库能检索到的锚点比例」**。P1-1 若只改 SQL 而不动收集策略，指标上限仍受 10 条约束。

---

## 4. 主要瓶颈（按证据强度排序）

**B1（强证据）top-5 窗口 + 文档顺序排序 ⇒ 结果被第 1 页垄断。**
证据：p1 召回 62.1%，p2 及以后 0/15；`literal` 排序键即 `chunk_index`；单文档 chunk 约 110 个（300 字符切分、18,219 chunks / 99 篇），top-5 只覆盖约 4.5%。

**B2（强证据）预算与证据池双重挤压。**
证据：33/43 题撞过 `limit_exceeded`，26/43 题证据池满，22/43 题以 `forced_answer` 收尾。检索轮次被摊薄，后段页码没有机会被问到。

**B3（结构性，未实测）`literal` 的整串子串匹配过于严格。**
`ILIKE '%<整串查询>%'`：多词查询要求整串连续出现，命中率天然极低；而它是工具的默认 mode。零命中率**未实测**（无遥测），需要在阶段 C/D 用固定查询量出来。

**B4（待验证）FTS 的词法处理。**
`to_tsvector('simple')` 不做词形还原（`detect` ≠ `detection`）；`websearch_to_tsquery` 对未加引号的多词按 AND 处理；连字符术语（`multi-scale`）与 `-` 负号语法的交互需要实测确认。这三条都**尚未在本仓库验证**，只能作为阶段 C 的待测项，不作为结论。

---

## 5. 阶段 B：最小优化方案（三选一，不叠加）

排序原则：**先用离线数据选出证据最充分的一个，再改代码**。三个候选都不动工具预算、不动语义指标口径。

**B-0（前置，必做）离线检索基准。**
用现有 118 个锚点、固定查询集、当前语料，测 `literal` / `fts` / `hybrid` 的 Recall@5/@10/@20。这一步不花钱、不调模型，是后续所有判断的依据。**没有它就不改代码。**

**B-1 结果页内多样性（首选，改动最小）。**
在同一文档内按页分流，限制单页最多 2 条，让 top-5 覆盖至少 3 个不同页段；实现上是在仓储层加 `row_number() over (partition by document_id, page_start order by <现有排序>)` 再取 `rn <= 2`。
- 针对 B1，SQL 侧改一处，不动融合、不动路由、不动工具参数。
- 风险：稀释同页高密度相关内容；需要离线验证 precision 不降。

**B-2 FTS 查询从 AND 改为 OR + 覆盖度排序。**
把 `websearch_to_tsquery` 换成显式 `to_tsquery('simple', 't1 | t2 | ...')`，仍用 `ts_rank` 排序。目的是让多词查询不再"缺一个词就零命中"。
- 针对 B3/B4 候选面，改动集中在一个函数。
- 风险：候选变宽、噪声上升；`ts_rank` 对短 chunk 有偏。

**B-3 `literal` 词级 OR 降级。**
把整串 `ILIKE` 改为「按词 OR + 命中词数排序」。这是三者中语义变化最大的，只有在 B-0 测出 literal 零命中率显著偏高时才做。

**明确不做**：embedding / pgvector / 外部检索服务；改 PDF、锚点、题集；改工具预算；重跑 90 题付费实验；动 P1-2/3/4 的功能面。

---

## 6. 阶段 C：测试先行（用户 11 项要求 → 落点）

先补测试，再改实现。全部用专用 `docurag_test` 库 + 固定小语料，不碰开发库。

| 要求 | 落点 |
|---|---|
| 精确术语检索 | `tests/test_chunk_search_repository.py` 扩展：单术语命中唯一 chunk |
| 英文缩写及全称 | 新增：`EER` / `equal error rate` 双写命中 |
| 多词组合 | 新增：多词查询在 AND 与 OR 两种构造下的候选差异 |
| 查询词不存在 | 新增：零命中返回空列表，不抛错 |
| FTS 与 literal 交集 | 新增：同 query 两路返回的 `(doc, chunk)` 交集断言 |
| RRF 去重与稳定排序 | `tests/test_search_orchestrator.py` 扩展：重复 key 不计双分、同分按 `(rank, key)` 稳定 |
| 同一文档多 chunk | 新增：单文档 10 个 chunk、top-5 的选取集合确定 |
| 错误文档过滤 | 新增：`document_id` 过滤后不得返回他文档 |
| top-k 截断边界 | 新增：`limit=1/5/20` 边界，含恰好等于候选数 |
| SQL 超时与回滚 | 扩展 `tests/test_search_transaction_failure.py` / `test_search_savepoint_fallback.py` |
| 索引与查询计划 | 新增：`EXPLAIN` 断言命中 `ix_chunks_content_fts` / `ix_chunks_content_trgm`，不做全表顺序扫描 |

---

## 7. 阶段 D：离线对照设计

同一题集、同一 118 锚点、同一语料，只换检索实现。

- **指标**：Evidence Recall（micro/macro）、全锚点命中率、单查询 P50/P95 延迟、SQL 执行次数、无关结果比例（以 `1 - 命中数/返回数` 作代理）。
- **三组固定查询**（都不依赖 LLM）：
  - Q-A：锚点原文整行（上界，最乐观）；
  - Q-B：锚点内容词（去停用词，模拟"合理查询"）；
  - Q-C：题干字段词（`dataset`/`evaluation`/`model`…，即当前确定性规划器的形态）。
- **判据**：至少一组查询下 Recall@5 提升 ≥ 5pp，且同组无关结果比例不上升。达不到就不改。
- **命名纪律**：只能叫 **Retrieval Offline Evaluation**，不能据此宣称 Agent 质量提升——后者必须跑新的真实 Agent 对照 run（且需你批准付费）。

---

## 8. 需要你决定的三件事（阻塞项）

1. **数据库环境（硬阻塞）**。今天 `wsl.exe` 仍被程序黑名单拦截，`127.0.0.1:5432` 无监听；`tests/conftest.py` 强制要求 `TEST_DATABASE_URL` 指向 `docurag_test`。阶段 C 的测试与阶段 D 的离线基准**都跑不了**。可选：把 wsl.exe 移出黑名单 / 你把 Postgres 端口转发到 Windows 环回 / 你自己在 WSL 里跑我给的命令。
2. **是否批准扩展检索遥测**。建议在工具执行记录里加 `query / mode / document_id / limit / returned_chunk_ids / returned_count`（不含正文）。这是唯一能真正区分 Query Planning vs Candidate vs Ranking 的办法；只影响未来 run，不回溯、不改冻结快照。属于 Agent/API 改动，需要你单独批准。
3. **`limit` 上限是否允许动**。当前工具层硬压 5。放宽到 8–10 是最省事的召回手段，但直接抬高 token 成本，且和"控制工具调用次数"的目标有张力。我倾向**先不动**，靠 B-1 的多样性把 5 个名额用满。

---

## 9. 与冻结基线的关系

- 不修改：`evaluation/results/agent_quality_aq-20261123-192908.*`、`agent_quality_m6c_manifest.json`、`evaluation/questions/v2/*`、人审 CSV、`docs/p0-4-evaluation-baseline-plan.md`。
- 阶段 D 的对照结果另存新文件，不覆盖 M6-B/M6-C 产物。
- 本轮只产出本文件；**未提交、未推送**。

---

## 10. B-0 交付：离线检索基准与最小遥测（2026-11-24）

> **状态**：代码、固定查询集、离线报告骨架均已就绪并通过本地纯逻辑验证；**尚未在 WSL 连库实测**，因此本节不含任何 Recall@5/10/20 数字，也不宣称任何优化有效。
> **授权边界**：仅 B-0（离线基准 + 最小遥测）获批；B-1 / B-2 / B-3 的实际检索算法修改**未批准、未实施**。
> **衔接**：§9 的"本轮只产出本文件"指阶段 A 审计轮次；本节记录其后获批的 B-0 实施轮次，§8 的阻塞项 1 由"用户进 WSL 跑命令"解决。

### 10.1 交付清单（12 个文件，全部未提交、未推送）

| 组 | 文件 | 性质 | 作用 |
|---|---|---|---|
| 评估层新增 | `app/evaluation/agent_quality/retrieval_trace.py` | 新增 | 最小遥测结构、`TraceCollector`、`ContextVar` 绑定、`TraceSink`、`ReadOnlyViolation` |
| 评估层新增 | `app/evaluation/agent_quality/b0_queries.py` | 新增 | 固定查询集生成、Recall@k、candidate/ranking 失败分层 |
| 评估层新增 | `app/evaluation/agent_quality/b0_report.py` | 新增 | 只读 SQL 守卫、报告聚合、Markdown 渲染、`guard_write_statement` |
| 评估层新增 | `app/evaluation/agent_quality/b0_runner.py` | 新增 | DB 无关的 runner core（`search_fn` 可注入，便于纯逻辑测试） |
| 生产对象接线 | `app/agent/tool_executor.py` | **修改** | `__init__` 增加 `trace_sink=None`，`execute()` 末尾调用 `on_tool` |
| 生产对象接线 | `app/services/search_orchestrator.py` | **修改** | `__init__` 增加 `trace_sink=None`，RRF 前后调用 `on_fusion` |
| 脚本 | `scripts/generate_b0_query_set.py` | 新增 | 生成 / `--check` 校验固定查询集 |
| 脚本 | `scripts/run_b0_retrieval_benchmark.py` | 新增 | `docurag_dev` 只读基准 runner |
| 测试 | `tests/test_b0_retrieval_trace.py` | 新增 | 遥测默认值、脱敏、隔离、融合观测、只读守卫、快照不变 |
| 测试 | `tests/test_b0_queries.py` | 新增 | 查询集形状、分组、指纹、Recall/P95 口径 |
| 测试 | `tests/test_b0_retrieval_db.py` | 新增 | WSL 专用：真实 PostgreSQL 链路（`docurag_test`） |
| 冻结输入产物 | `evaluation/questions/b0/agent_quality_b0_queries.json` | 新增 | 354 条固定查询 |

两处生产改动均为**可选参数 + 默认值 `None`**；`ToolExecutor` / `SearchOrchestrator` 现有全部调用点无需改动，正式 `AgentToolRecord` 与 `/agent/query` 返回字段**未改**。

### 10.2 固定查询集（唯一冻结输入）

| 字段 | 值 |
|---|---|
| `version` | `b0-v1` |
| `n_queries` | 354（A / B / C 各 118） |
| `n_anchors` | 118 |
| `n_cases_with_anchors` | 63 |
| `retrieval_modes` | `literal` / `fts` / `hybrid` |
| `top_k_values` | 5 / 10 / 20 |
| `candidate_limit` | 20（**仅**离线截断用，不改生产 `limit`） |
| `dataset_sha256` | `080d38b499b2408d6a498140d8643fe9947cae7c9cb02d60996dac8a8be8c04b` |
| `query_set_sha256` | `566379ee1ffbe2e8977aa2e65ed454b1574e0ece6f11b867be075bd87fec7e33` |
| 绑定 `evaluation_run_id` | `aq-20261123-192908`（M6-B） |

生成规则（已写入文件 `generation_rules`，可复算）：

- **A 组**：锚点原文逐字查询，**上界**，用于测"检索器能否返回一个已知的逐字片段"，**永远不能报成真实用户查询召回率**。
- **B 组**：锚点内容关键词（小写、去功能词与通用学术词、保序去重、取前 8 个）。
- **C 组**：题干字段词（`question + expected_fields + reference_answer_points`，渲染 `{first}/{second}/{third}` 占位符，仅去功能词、保留 `dataset/metrics/accuracy` 等字段词）。
- **A/B/C 独立聚合**，不跨组混合。
- `document_id` **固定为锚点自己的文档**，三组/modes/top-k 一致：隔离"文档内 chunk 检索"这一 P1-1 阶段 A 失败层；相对可能省略该过滤条件的真实 Agent，这是**上界**。
- `hybrid` 复用现有 `reciprocal_rank_fusion(k=60)`，融合前候选与融合后排名写入 Trace，用于分离 candidate 失败与 ranking 失败。

### 10.3 最小遥测（默认关闭，只影响未来 run）

- `ContextVar` 绑定 `(run_id, case_id, tool_call_id)`，多请求 / 多线程 / 多 Collector 相互隔离。
- 默认**不记录原始 query**，只记 `query_reference = qr-<sha256[:12]>`；显式开启 `include_raw_query` 才记原文。
- 不记 PDF 正文、API Key、模型 reasoning；异常只记 `error_type`，不记消息。
- `TraceSink` 吞掉所有异常，遥测故障不影响检索结果。
- `on_tool()` 记录返回 chunk ids / ranks / status / elapsed；`on_fusion()` 记录融合前各路候选与融合后排名。
- **不回溯、不改冻结快照**；M6-B 快照仍无 query/mode/returned_chunk_ids，§3 的观测缺口对历史数据依然成立。

### 10.4 本地已验证（Windows 侧，不连库）

| 验证项 | 口径 | 结果 |
|---|---|---|
| 测试先行 | 首轮 `unittest` | 2 × `ImportError`（模块不存在，**预期失败**） |
| B-0 纯单测 | `unittest` × 2 模块 | **Ran 31 tests / OK**（failures=0, errors=0, skipped=0） |
| 行为不变回归 | `pytest -q --noconftest` × 6 文件 | **55 passed**（31 个 B-0 + 24 个既有 `tool_executor` / `search_orchestrator` / `hybrid` / `observability` 纯测试） |
| 静态校验 | 编译 + 导入 + fail-closed | 11 文件编译 OK、8 模块导入 OK、非 `docurag_dev` 连接串被拒绝、**0 errors** |
| 全链路（假 `search_fn`） | 查询集 → `b0_runner` → `build_report` → `render_markdown` | 18 行；hybrid 候选池 40 → ranked 20；`measured` / `awaiting` 状态机正确；**无编造数字** |
| `--from-rows` 空数据 | 不连库重建报告 | `awaiting_benchmark_data`、指标全 `None`、对照表全 `n/a` |
| 冻结产物 | 字节哈希 | M6-B 快照 `00ed2cdbac5a3314ff…` **未变**；人审 CSV、M6-C Manifest、引用定位附表均 present；题集 90 cases 未动 |

实现过程中修正的两处问题（均为**测试/守卫精度**问题，非检索算法问题）：

1. `test_trace_on_does_not_change_results` 初版比较含墙钟 `elapsed_ms` 的整个 `execution_log`，两次独立执行必然不等 → 改为只比确定性字段（`retriever / status / result_count / error_type / fusion_method / candidate_sources`）。
2. engine 的 `before_cursor_execute` 初版使用严格 `assert_read_only_statement`，会误伤驱动初始化 `SET` → 拆出 `guard_write_statement`（只精准拦写 / DDL / 多语句）；连接级 `default_transaction_read_only=on`（PG 内核拒绝写）仍是主保证，两层都不可被脚本绕过。

### 10.5 WSL 侧待执行命令（由用户执行）

前置：`cd ~/projects/docurag`；使用项目 `.venv`（基于 conda `DocuRAG`）；`.env` 的 `DATABASE_URL` 指向 `docurag_dev`（已确认），`.env.test` 指向 `docurag_test`；`127.0.0.1:5432` 可达。若端口未监听，步骤 3–5 会直接失败——**回传失败信息即可，不要改脚本绕过**。

```bash
cd ~/projects/docurag

# 1) 固定查询集复现校验（纯内存，不连库、不写文件）
.venv/bin/python -m scripts.generate_b0_query_set --check

# 2) B-0 纯单测（不连库）
.venv/bin/python -m unittest tests.test_b0_retrieval_trace tests.test_b0_queries -v

# 3) DB 写入型测试（仅 docurag_test；run_tests.py 强制校验库名、
#    覆盖 DATABASE_URL 并关闭鉴权；SAVEPOINT 隔离、结束回滚）
.venv/bin/python -m scripts.run_tests -q --tb=short tests/test_b0_retrieval_db.py

# 4) 只读基准冒烟（每组前 5 条；连接 docurag_dev）
.venv/bin/python -m scripts.run_b0_retrieval_benchmark \
    --run-id smoke-1 --max-queries 5

# 5) 全量基准（354 条 × literal/fts/hybrid）
.venv/bin/python -m scripts.run_b0_retrieval_benchmark \
    --run-id 20261124-wsl1

# 6) 从已有 rows 重算报告（不连库，快照/派生分离，原 rows 不覆盖）
.venv/bin/python -m scripts.run_b0_retrieval_benchmark \
    --run-id 20261124-wsl1 \
    --from-rows evaluation/results/agent_quality_b0_20261124-wsl1.rows.json
```

可选参数：`--groups A,B,C`、`--modes literal,fts,hybrid`、`--query-set <path>`、`--database-url <url>`（**仍会校验必须解析为 `docurag_dev`**，fail-closed）。

### 10.6 产出文件与状态语义

`--run-id` 决定文件名，全部落在 `evaluation/results/` 且只新增 `agent_quality_b0_*` 派生文件：

| 文件 | 含义 |
|---|---|
| `agent_quality_b0_<run>.rows.json` | 逐查询实测行（**原始、可复算**） |
| `agent_quality_b0_<run>.report.json` | 聚合报告（Recall@5/10/20、candidate hit rate、P50/P95、SQL 次数、失败分层） |
| `agent_quality_b0_<run>.report.md` | 对照表 |
| `agent_quality_b0_<run>.manifest.json` | 环境 / 哈希 / 只读校验 / 边界声明 |

`report.status` 语义：`awaiting_benchmark_data`（无实测行，指标全 `None`）或 `measured`（有实测行）。`--from-rows` 只重算派生报告，**不覆盖原始 rows**。

**两种 Recall 分母不同，禁止混用**：本基准产出的是 *PostgreSQL Retrieval Recall*（已知目标文档、固定 query、top-k 截断）；M6-B 的 `0.542` 是 *Agent Collected Evidence Recall*（模型自主规划 + 工具预算 + `collect_evidence(max_evidence=10)` 挤压后的比例）。离线基准不调用 LLM，**不能据此宣称完整 Agent 质量提升**。

### 10.7 边界与明确不做

- 不改检索排序算法；不提高 `SearchChunksArgs.limit`（仍 1..5）；`candidate_limit=20` 只用于离线截断。
- 不调用任何模型 / 付费 API。
- `docurag_dev` **全程只读**（连接级 + 应用层守卫）；写入型测试只允许 `docurag_test`。
- 不修改任何 P0-4 冻结产物（M6-B 快照、M6-C Manifest、题集、人审 CSV、定位附表、计划文档 §5.9）。
- 不改正式 API 返回字段；Trace 默认关闭。
- **没有实测数据不得宣称优化有效**；A 组是上界，不是用户查询召回率。
- 不自动提交、不推送。

### 10.8 下一步（等待用户回传 WSL 结果）

1. 依据实测 `rows.json` 生成正式 B-0 离线基准报告（含 Recall@5/10/20 对照、P95、失败分层、融合前后观测）。
2. 用**实测数据**比较 B-1 / B-2 / B-3 的预期收益与风险，推荐**一项**优先优化；无数据则只列假设，不下结论。
3. 实际算法修改须单独批准后方可实施，且仍须"测试先行 → 改代码 → 检查 diff → 不自动提交"。

---

## 附录：43 道 retrieval 主失败题明细

分类：C=文档已检索到该页深度但 chunk 缺失；E=仅检索到更早页；D=文档完全未出现。

| # | qid | category | 命中/锚点 | 未命中类别 | evidence | calls | limit_exceeded | status |
|---|---|---|---|---|---|---|---|---|
| 1 | c1-001 | single_paper_fact | 1/2 | C | 9 | 14 | 4 | forced_answer |
| 2 | c1-003 | single_paper_fact | 0/1 | C | 10 | 12 | 2 | partial_evidence |
| 3 | c1-004 | single_paper_fact | 0/2 | C+C | 10 | 12 | 2 | partial_evidence |
| 4 | c1-005 | single_paper_fact | 1/2 | C | 8 | 10 | 0 | forced_answer |
| 5 | c1-006 | single_paper_fact | 1/2 | C | 5 | 12 | 2 | forced_answer |
| 6 | c1-007 | single_paper_fact | 1/2 | C | 3 | 8 | 0 | completed（早停） |
| 7 | c1-008 | single_paper_fact | 1/2 | C | 10 | 7 | 0 | partial_evidence |
| 8 | c1-009 | single_paper_fact | 1/2 | C | 3 | 12 | 2 | forced_answer |
| 9 | c1-011 | single_paper_fact | 1/2 | E | 10 | 13 | 3 | partial_evidence |
| 10 | c1-012 | single_paper_fact | 1/2 | C | 9 | 9 | 0 | forced_answer |
| 11 | c1-013 | single_paper_fact | 0/2 | C+C | 10 | 9 | 0 | forced_answer |
| 12 | c1-015 | single_paper_fact | 1/2 | C | 10 | 12 | 2 | forced_answer |
| 13 | c1-017 | single_paper_fact | 1/2 | C | 6 | 7 | 0 | completed（早停） |
| 14 | c1-018 | single_paper_fact | 1/2 | C | 7 | 13 | 3 | forced_answer |
| 15 | c2-002 | cross_paper_comparison | 1/2 | C | 10 | 13 | 3 | partial_evidence |
| 16 | c2-003 | cross_paper_comparison | 0/2 | C+C | 5 | 12 | 2 | forced_answer |
| 17 | c2-005 | cross_paper_comparison | 1/2 | C | 10 | 11 | 1 | partial_evidence |
| 18 | c2-006 | cross_paper_comparison | 1/2 | C | 9 | 11 | 1 | forced_answer |
| 19 | c2-007 | cross_paper_comparison | 0/2 | C+C | 10 | 13 | 3 | forced_answer |
| 20 | c2-008 | cross_paper_comparison | 0/2 | C+C | 10 | 8 | 0 | completed（早停） |
| 21 | c2-009 | cross_paper_comparison | 1/2 | C | 9 | 8 | 0 | forced_answer |
| 22 | c2-010 | cross_paper_comparison | 1/2 | C | 7 | 12 | 2 | partial_evidence |
| 23 | c2-012 | cross_paper_comparison | 1/2 | C | 10 | 12 | 2 | partial_evidence |
| 24 | c3-001 | multi_field | 0/2 | C+C | 10 | 12 | 2 | partial_evidence |
| 25 | c3-002 | multi_field | 0/1 | C | 10 | 13 | 3 | partial_evidence |
| 26 | c3-003 | multi_field | 1/2 | E | 3 | 15 | 5 | forced_answer |
| 27 | c3-004 | multi_field | 1/2 | C | 9 | 11 | 1 | forced_answer |
| 28 | c3-005 | multi_field | 0/1 | C | 10 | 14 | 4 | forced_answer |
| 29 | c3-006 | multi_field | 1/2 | C | 10 | 13 | 3 | partial_evidence |
| 30 | c3-010 | multi_field | 0/2 | C+C | 10 | 11 | 1 | forced_answer |
| 31 | c3-011 | multi_field | 1/2 | E | 10 | 11 | 1 | forced_answer |
| 32 | c4-015 | unanswerable | 0/1 | C | 7 | 10 | 0 | completed（早停） |
| 33 | c4-018 | unanswerable | 0/2 | C+C | 10 | 12 | 2 | partial_evidence |
| 34 | c5-002 | conflicting_evidence | 1/2 | C | 10 | 12 | 2 | partial_evidence |
| 35 | c5-003 | conflicting_evidence | 0/2 | C+E | 10 | 10 | 0 | partial_evidence |
| 36 | c5-004 | conflicting_evidence | 1/2 | C | 10 | 12 | 2 | forced_answer |
| 37 | c5-006 | conflicting_evidence | 1/2 | C | 10 | 12 | 2 | partial_evidence |
| 38 | c5-007 | conflicting_evidence | 1/2 | C | 3 | 12 | 2 | forced_answer |
| 39 | c5-008 | conflicting_evidence | 1/2 | C | 10 | 12 | 2 | forced_answer |
| 40 | c6-001 | multi_hop | 0/2 | C+C | 10 | 12 | 2 | partial_evidence |
| 41 | c6-003 | multi_hop | 0/1 | C | 10 | 14 | 4 | partial_evidence |
| 42 | c6-004 | multi_hop | 0/2 | D+D | 6 | 11 | 1 | forced_answer |
| 43 | c6-006 | multi_hop | 1/2 | E | 10 | 14 | 4 | forced_answer |
