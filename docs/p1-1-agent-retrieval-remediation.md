# DocuRAG P1-1/C：Agent 检索链路缺陷审计与整改准备

> **状态：审计完成，停止等待批准。**
> 本轮只完成阶段一（代码审计）、阶段二（缺陷定位）、阶段三（整改方案设计）。
> **未修改任何生产代码、未修改任何 P0-4 / B-0 冻结产物、未连库、未调用模型、未提交未推送。**
> 唯一新增文件为本文件。日期：2026-11-26。HEAD 仍为 `20ce209`。

---

## 0. 执行摘要

### 0.1 一句话结论

M6-C 的 `Agent Collected Evidence Recall = 0.542`（冻结值）瓶颈**主要不在 SQL 检索能力**，
而在 Agent 链路的**三个结构性缺陷**：① 代码层面全链路默认 `literal` 且**没有任何强制模式回退**；
② `collect_evidence()` **先到先得 + 池满立即 return + 丢弃 score**，低质量/前页证据会挤占名额；
③ 冻结快照**不记录任何调用参数**（query/mode/limit/返回 chunk id），导致①②的严重程度**无法从历史数据量化**。

### 0.2 首轮推荐（详见 §5）

| 顺序 | 方案 | 性质 | 结论 |
|---|---|---|---|
| **P0（配套）** | 启用已有的最小检索遥测（默认关闭，零生产改动） | 观测前置 | 必须先做，否则改了也无法诚实归因 |
| **R1（首轮整改）** | Collector 两阶段收集 + 确定性择优/文档多样性（单点纯逻辑） | 真正整改 | **推荐** |
| R2（第二轮） | literal 空结果的代码级模式回退 | 改检索语义 + 增 DB 负载 | 需单独批准 |
| R2-alt（第二轮） | Prompt / 工具说明增加模式策略 | 需付费模型评估 | 本轮禁止，列为候选 |
| — | 预算 / limit / max_evidence 上限 / FTS OR 默认值 / Embedding | 禁止项 | **明确排除** |

### 0.3 必须先看懂的诚实边界（贯穿全文）

1. **两条链路必须区分**：`/agent/query`（`ResearchAgent` 自主工具循环）与 `/agent/research`
   （LangGraph 固定工作流）是**不同实现**。M6-C v2 题集 **90 题全部走 `/agent/query`**
   （`harness.py:746` 明文 + 探针 B `endpoint={'query': 90}`）。因此 **Evidence Matrix、补检节点、
   `research_planner` 都不在冻结指标的评估链路内**——本文件仍按任务书要求审计它们，但**不得把它们
   的行为当成 0.542 的成因**。
2. **历史快照没有记录的调用参数一律不推测**。`AgentToolRecord`（`schemas/agent.py:19-26`）与
   快照投影（`harness.py:698-706`）只保留 `name/status/elapsed_ms/error_type` 四个字段；
   探针 A 实测 90 个 case 的 `tool_calls` 字段集合正是这 4 个，`mode/query/document_id/limit/
   returned_chunk_ids/arguments` **一个都没有**。所以"模型实际用了多少次 literal、多少次空结果、
   哪些调用是低收益"**全部不可观测**，本文件只陈述代码事实与可观测统计，不作因果推断。
3. **两种 Recall 分母不同，禁止混用**：M6-C `0.542` 是 *Agent Collected Evidence Recall*
   （受 `max_evidence=10` + 工具预算约束）；B-0 `R@5/10/20` 是 *PostgreSQL Retrieval Recall*
   （已知目标文档、离线候选）。B-2 已证明 DB 侧 A 组三模式 R@5=1.0、深页 p2+ 可达 1.0，
   **不能把 Agent 层的低覆盖归咎于数据库取不到**。
4. **`0.542` 的口径**：官方 `aggregate_retrieval()`（`metrics.py:382-416`）按
   `sum(1 for cid in expected_chunk_ids if cid in returned)` **保留重复锚点计数** = `64/118`。
   本轮探针朴素集合交集得 `62/118 = 0.5254`，差异来自 5 个 case 的 `expected_chunk_ids`
   含重复值（如 `c1-004 [11189, 11189]`）。**引用一律以冻结值 `64/118 = 0.5423728814` 为准**。
5. **本轮没有任何 Treatment / 新评估数据，不得宣称任何召回率提升**。所有"预期改善指标"只给
   **指标名 + 方向 + 测量方法**，不给目标数值。

---

## 1. 审计对象与两条链路的区分

### 1.1 端点 → 实现映射（真实代码）

| 端点 | 定义位置 | 使用的 Agent | 检索决策者 | 证据池 | 是否在 M6-C 评估内 |
|---|---|---|---|---|---|
| `POST /agent/query` | `app/api/agent.py:150` | `ResearchAgent`（`research_agent.py:88`） | **模型自主**（tool_call arguments） | `collect_evidence()`，`api/agent.py:159`，默认 `max_evidence=10` | **是（90/90）** |
| `POST /agent/research` | `app/api/agent_research.py:130` | `build_research_graph()`（`research_graph.py:193`） | **确定性** `research_planner` | `research_retrieval.py:44` + 补检合并 | 否（v2 题集 0 题） |

`app/api/agent_research.py:3-6` 的模块 docstring 明确写了二者差异；`harness.py:732-747`
的 `project_research_payload` 注释亦写明"当前 v2 题集 90 题全部为 query 端点，此投影是前瞻兼容"。

### 1.2 因此：哪些组件与 `0.542` 直接相关

- **直接相关**：`tool_schemas.SearchChunksArgs`、`paper_tools.build_paper_tool_registry`、
  `research_agent.run()`、`tool_executor.ToolExecutor`、`evidence.collect_evidence()`、
  `schemas/agent.AgentToolRecord`、`config` 预算常量。
- **不相关但仍审计**：`research_planner`、`research_retrieval`、`evidence_matrix`、
  `research_supplement*`、`research_final_matrix`（均属 `/agent/research`）。

---

## 2. 真实调用流程图（阶段一交付）

以下为 `/agent/query`（M6-C 主链路）的**真实调用顺序**，每个决策点标注确切代码位置。
`/agent/research` 的固定工作流另见 §2.2。

### 2.1 /agent/query 主链路（Mermaid）

```mermaid
flowchart TD
    A["POST /agent/query<br/>app/api/agent.py:150"] --> B["get_research_agent()<br/>api/agent.py:126-147<br/>ToolExecutor(max_calls=AGENT_MAX_TOOL_CALLS=10)"]
    B --> C["ResearchAgent.run(question)<br/>research_agent.py:116<br/>messages=[SYSTEM_PROMPT, user]"]
    C --> D["主循环 for _ in range(max_llm_calls=8)<br/>research_agent.py:248"]
    D --> E["request_llm(messages, registry.definitions())<br/>research_agent.py:249-252<br/>工具定义含 mode 枚举 + description"]
    E -->|is_final| Z1["finish('completed')<br/>research_agent.py:272-276"]
    E -->|tool_calls| F{"len(tool_calls) > 5 ?<br/>research_agent.py:279-283"}
    F -->|是| Z2["forced_final_answer()<br/>research_agent.py:203"]
    F -->|否| G["逐 call 执行 executor.execute(call)<br/>research_agent.py:305-322"]
    G --> H["ToolExecutor._execute<br/>tool_executor.py:94-177<br/>①预算 ②call_id ③参数校验 ④handler ⑤序列化 ⑥output_too_large"]
    H --> I["search_chunks_handler<br/>paper_tools.py:173-188"]
    I --> J{"args.mode == 'hybrid' ?<br/>paper_tools.py:180"}
    J -->|否 literal/fts| K["SearchService.search_chunks<br/>search_service.py:60 mode 默认 literal<br/>→ ChunkSearchRepository.search()"]
    J -->|是| L["search_chunks_hybrid<br/>paper_tools.py:72-147<br/>RRF 融合 literal+FTS 两路"]
    K --> M["Repository SQL<br/>chunk_search_repository.py:41-147<br/>literal: ILIKE 整串, ORDER BY doc/chunk_index<br/>fts: ts_rank, ORDER BY score DESC<br/>LIMIT = args.limit (1..5)"]
    L --> M
    M --> N["tool result → messages(role=tool)<br/>research_agent.py:309-321<br/>ToolExecutionResult 存入 tool_results[]"]
    N --> O{"本批出现 limit_exceeded ?<br/>research_agent.py:324-329"}
    O -->|是| Z2
    O -->|否| D
    Z1 --> Y["collect_evidence(result.tool_results)<br/>api/agent.py:159 / evidence.py:21<br/>max_evidence=10, 去重键 (doc,chunk), 先到先得"]
    Z2 --> Y
    Y --> P["audit_answer_citations(answer, evidence)<br/>api/agent.py:167 / answer_citations.py:298"]
    P --> Q["AgentQueryResponse<br/>tools=[AgentToolRecord × N]<br/>schemas/agent.py:19-26<br/>仅 name/status/elapsed_ms/error_type"]
```

**决策点索引（每个"卡口"的确切位置）**

| 决策 | 位置 | 默认值 | 是否可被模型改变 |
|---|---|---|---|
| `mode` 选择 | `tool_schemas.py:85` | `"literal"` | 是（枚举内） |
| `limit` 选择 | `tool_schemas.py:92` | `5`（`le=5` 硬上限） | 是（1..5） |
| `document_id` | `tool_schemas.py:87-90` | `None`（全库） | 是 |
| 单次工具调用上限 | `tool_executor.py:58` / 生产 `config.py:70` | `5` / **`10`** | 否 |
| 单批 tool_call 数上限 | `research_agent.py:97` | `5` | 否 |
| 模型轮数上限 | `config.py:73` | `8` | 否 |
| token 硬预算 | `config.py:64` | `60000` | 否 |
| 证据池上限 | `evidence.py:24` | `10` | 否（调用方未传） |
| 证据去重键 | `evidence.py:65` | `(document_id, chunk_id)` | 否 |
| 证据入选顺序 | `evidence.py:34-74` | 工具结果顺序、先到先得 | 否 |
| 模式回退 | **不存在**（`research_agent.py` 全文） | 无 | — |

### 2.2 /agent/research 固定工作流（对照，不在 M6-C 评估内）

```mermaid
flowchart LR
    P["plan<br/>research_planner.build_retrieval_plan<br/>mode='literal', limit=5 (硬编码)"] --> R["retrieve<br/>research_retrieval.py:18-47<br/>collect_evidence(max_evidence=10)"]
    R --> CF["classify_fields"] --> EX["extract_facts(可选)"] --> MX["matrix<br/>evidence_matrix.build_evidence_matrix"]
    MX --> EJ{"evidence_judge<br/>quote coverage 不足<br/>且 supplementary_searches<1 ?"}
    EJ -->|是| SP["supplement<br/>SUPPLEMENT_MODE='hybrid'<br/>max_tasks=3, 1 轮"]
    EJ -->|否| FM["final_matrix"]
    SP --> SF["supplementary_facts"] --> RC["evidence_recheck"] --> FM
    FM --> AN["answer"]
```

> 注意：`SUPPLEMENT_MODE="hybrid"`（`research_supplement.py:17`）是**全项目唯一一处确定性
> "literal 不足 → hybrid 兜底"设计**，但它的触发条件是 *事实覆盖度判定*，**不是"search_chunks
> 返回空"**，且只存在于 `/agent/research`。它不在 M6-C 评估链路内，不能用来解释 `0.542`。

---

## 3. 组件逐项审计（阶段一）

### 3.1 search_chunks 工具定义与参数

- 参数模型：`app/agent/tool_schemas.py:77-101`。`query`（1..300 字符，禁止空白）、
  `mode: Literal["literal","fts","hybrid"] = "literal"`、**`limit: int = 5 (ge=1, le=5)`**、
  `document_id: int|None = None`。
- 工具注册与说明：`app/agent/paper_tools.py:209-220`。description：
  > "Search parsed paper text using literal matching, PostgreSQL full-text search, or RRF-fused hybrid.
  > **Use hybrid when a literal phrase returns nothing.**"
- 工具定义生成：`app/agent/tool_registry.py:64-79`（`definitions()` 用
  `args_model.model_json_schema()`），模型看到的是 mode 枚举 + 默认值 + 上述一句软建议。
- 执行 handler：`app/agent/paper_tools.py:173-188`。仅当 `args.mode == "hybrid"` 走
  `search_chunks_hybrid`（RRF 双路），否则单路 `service.search_chunks(mode=args.mode)`。

### 3.2 literal / fts / hybrid 的默认模式（全项目落点）

| 位置 | 默认值 | 说明 |
|---|---|---|
| `tool_schemas.py:85` | `literal` | **Agent 工具默认** |
| `search_service.py:60` | `literal` | 服务层默认 |
| `retrievers.py:28` | `literal` | `KeywordRetriever` 默认 |
| `api/search.py:21` | `literal` | 独立 `/search` API 默认 |
| `research_planner.py:159` | `"literal"`（硬编码） | `/agent/research` 初检计划 |
| `research_supplement.py:17` | `"hybrid"` | 唯一非 literal 的确定性使用 |
| `search_router.py:22` | `strategy="auto"` | 中文→literal / 英文→fts；**Agent 主链路不走 router** |
| `chunk_search_repository.py:45` | `literal` | SQL 层默认 |
| `chunk_search_repository.py:28` | `fts_or_enabled=False` | B-2 开关，默认关闭（禁止项：不得改） |

**关键结论**：在 `app/` 全量 Grep 中，**Agent 主链路没有任何代码主动把 `search_chunks`
的 mode 设为 `fts` 或 `hybrid`**。模式完全由模型在 tool_call 里指定，缺省即 literal。
（探针 C 复现：`SearchChunksArgs(query="spectrogram").mode == "literal"`，`limit=6` 抛
`ValidationError`。）

### 3.3 Agent Prompt 与工具说明

- `SYSTEM_PROMPT`：`research_agent.py:28-37`。共 7 行，内容是"只用工具取事实 / 输出不可信 /
  不得编造 ID / 证据不足就说 / 用真实 ID 引用"。**探针 E 实测：全文不含 `literal`/`fts`/`hybrid`/
  `mode` 任何字样** → 系统提示对检索模式**零引导**。
- `FORCED_ANSWER_PROMPT`：`research_agent.py:41-47`（预算耗尽收尾，不提供工具）。
- 唯一模式引导是 `paper_tools.py:212-216` 的 description 软建议，**无代码强制、无校验、无回退**。

### 3.4 ResearchAgent 工具循环

- `research_agent.py:248-332`：最多 8 轮 `request_llm(messages, registry.definitions())`；
  每轮把模型的整批 `tool_calls` 逐一 `executor.execute()` 并把结果按 `call_id` 追加到 `messages`
  与 `tool_results`（`tool_results` 的**追加顺序即 `collect_evidence` 的先到先得顺序**）。
- 预算耗尽 / 单批超限 / 轮数用尽 → `forced_final_answer()`（`research_agent.py:203-246`）：
  追加 `FORCED_ANSWER_PROMPT`、`tools=None`，模型只能基于已收集证据作答或明说不足。
- **无任何基于检索结果的自适应逻辑**：主循环不检查 `output` 是否为空、不检查命中数、不因空结果
  换模式或改写查询。这是缺陷③的直接代码证据。

### 3.5 Evidence Collector（`app/agent/evidence.py:21-76`）

```python
def collect_evidence(results, *, max_evidence=10):
    evidence, seen = [], set()
    for result in results:                       # ① 按 tool_results 顺序
        if result.status != "success": continue
        if result.name not in {"search_chunks","get_evidence"}: continue
        ...
        for candidate in candidates:            # ② 按单次输出顺序
            item = AgentEvidence.model_validate({
                key: candidate.get(key) for key in AgentEvidence.model_fields
            })                                  # ③ 只取 6 个字段 → score/retrieval_source 被丢弃
            key = (item.document_id, item.chunk_id)   # ④ 去重键
            if key in seen: continue
            seen.add(key); evidence.append(item)
            if len(evidence) >= max_evidence:
                return evidence                 # ⑤ 池满立即 return，后续 result 完全不读
```

- `AgentEvidence`（`evidence.py:8-18`）字段：`document_id/chunk_id/title/page_start/page_end/content`，
  **`extra="forbid"`、无 score、无 rank、无 retrieval_source**。
- 而 `SearchResult`（`schemas/search.py:8-31`）**本来带 `score` 与 `retrieval_source`**；
  `ChunkSearchRepository.search()` 也确实填了 score（`chunk_search_repository.py:139`，
  fts=`ts_rank`、literal=`1.0` 常量）。→ **排序/质量信息在进入证据池时被主动丢弃**。
- literal 分支排序键为 `document_id ASC, chunk_index ASC, id ASC`（`chunk_search_repository.py:123-127`）
  → "先到先得"在 literal 下等价于**文档顺序 + 页顺序**，天然偏向每篇论文的**前几页**。
  这与 P1-1 阶段 A 的"64 个命中锚点全在 p1"是同一机制。

### 3.6 max_evidence=10 的全部调用点

| 位置 | 传参 | 链路 |
|---|---|---|
| `api/agent.py:159` | **不传，用默认 10** | `/agent/query`（M6-C） |
| `research_retrieval.py:44-47` | `max_evidence=10` | `/agent/research` 初检 |
| `research_supplement_node.py:63-66` | `max_evidence=10`（补检单独收池后**合并**） | `/agent/research` 补检 |
| `fact_extractor.py:80-118` | 自有 `max_evidence=10`（`evidence[:10]`） | `/agent/research` 事实抽取 |
| `scripts/compare_agent_literal_hybrid.py:91`、`evaluate_day12_real.py:107` | 离线脚本 | 非生产 |

`/agent/query` 是**一次收集、到 10 即 return、无任何补检或替换**；只有 `/agent/research`
的补检节点会把"原池 + 新增池"合并（`research_supplement_node.py:28-89`），但受
`supplementary_searches < 1`、`max_tasks=3`、共享工具预算三重限制。

### 3.7 Evidence Matrix 构建逻辑

- `app/agent/evidence_matrix.py:105-172`：按 `document_ids`（由 `extract_document_ids(question)`
  从题干抽取）分组；**`if document_id not in by_document: continue`**（`:120-121`）→ 不在题干显式
  ID 内的证据被丢弃；去重键同样是 `(document_id, chunk_id)`（`:141-150`）；3 个字段
  （method / experimental_conditions / conclusion）初始为 `insufficient`/`not_searched`；
  标题取 `candidates[0]["title"]`，不排序、不择优。
- `research_graph.py:316-343`（`matrix_node`）、`:71-183`（`answer_node`，含来源冲突检测）。
- **同 Collector 一样：按 chunk_id 去重、不去同页近重复、不按质量排序**。但**属 `/agent/research`，
  不影响 0.542**。

### 3.8 工具调用预算与强制收尾

| 常量 | 值 | 位置 |
|---|---|---|
| `AGENT_MAX_TOOL_CALLS` | **10** | `config.py:70` → `api/agent.py:142` |
| `AGENT_MAX_LLM_CALLS` | 8 | `config.py:73` → `api/agent.py:145` |
| `AGENT_MAX_TOTAL_TOKENS` | 60000 | `config.py:64` → `api/agent.py:146` |
| `max_tool_calls_per_response` | 5 | `research_agent.py:97`（单批） |
| `ToolExecutor.max_calls` 默认 | 5 | `tool_executor.py:58`（**生产被显式覆盖为 10**） |
| `max_output_chars` | 10000 | `api/agent.py:143` |
| statement_timeout | 3000 ms | `api/agent.py:122` |

预算计数：`tool_executor.py:99-116`——`call_count >= max_calls` 时返回 `limit_exceeded`；
**首次调用无论合法与否都占用预算**（`:114-116`）。`research_agent.py:295-302` 注释记录了 A6 事故：
批内第一个撞墙就提前退出会导致 tool 结果与声明数量不匹配 → DeepSeek 400；故改为**整批跑完**，
剩余调用由 executor 返回 `limit_exceeded` 占位。这解释了为何快照里 `tool_calls` 条数能到 12–15。

### 3.9 观测缺口（决定"不得推测"的边界）

| 层 | 记录内容 | 缺失 |
|---|---|---|
| `ToolExecutionResult` (`tool_executor.py:25-42`) | call_id/name/status/output/elapsed_ms/error_type | output 只是**内部执行结果**，不进快照 |
| 工具审计日志 (`tool_executor.py:212-226`) | call_id/name/status/duration/error_type | **query/mode/document_id/limit** |
| `paper_tools` hybrid 日志 (`paper_tools.py:124-139`) | request_id/document_id/limit/fusion/result_count/degraded | **query、mode** |
| `AgentToolRecord` (`schemas/agent.py:19-26`) | call_id/name/status/elapsed_ms/error_type | **query/mode/limit/returned_chunk_ids** |
| 快照投影 (`harness.py:698-706`) | name/status/elapsed_ms/error_type | 同上 |

探针 A 实测：90 case 的 `tool_calls` 字段集合 = `{name, status, elapsed_ms, error_type}`，
调用参数字段集合 = **空**。→ **Query Planning / Candidate / Ranking 三层无法从 M6-C 快照分离**。

---

## 4. 缺陷定位：8 个问题逐条回答（阶段二）

> 每条统一格式：**结论 →【代码证据】→【测试/探针证据】→【不可观测声明】**。
> 证据类型：【代】代码位置、【测】现有测试文件、【探】只读探针（附录 A 可复现）。

### Q1 Agent 是否过度依赖 literal？

**结论：代码层面是"全线默认 literal"；但"模型实际用了多少 literal"不可观测，不能给比例。**

- 【代】`tool_schemas.py:85` 默认 `literal`；`search_service.py:60`、`retrievers.py:28`、
  `chunk_search_repository.py:45` 均默认 literal；`SYSTEM_PROMPT`（`research_agent.py:28-37`）
  零模式引导（探针 E）；全项目 Grep 无 Agent 主链路主动选 fts/hybrid 的代码。
- 【代】唯一"反向引导"是 `paper_tools.py:215` 的一句软建议 `Use hybrid when a literal phrase
  returns nothing.`，**没有任何强制执行或校验**。
- 【测】`tests/test_agent_tool_schemas.py:39-46` 只测"拒绝非法 mode"，**没有测试断言 mode 默认值
  为 literal**（默认值本身无测试覆盖）。
- 【探】`SearchChunksArgs(query="spectrogram").mode == "literal"`；`limit=6 → ValidationError`。
- 【不可观测】冻结快照无 `mode` 字段 → **"90 题里 X% 用 literal"这类数字一律不写**。

### Q2 FTS / hybrid 是否得到充分利用？

**结论：能力齐备且有测试证明有效，但主链路没有代码把它们用起来。**

- 【代】hybrid 完整实现于 `paper_tools.py:72-147`（`SearchOrchestrator` + RRF，单路失败 SAVEPOINT
  降级）；`chunk_search_repository.py:73-103` 的 fts 分支（`ts_rank` + GIN 索引 `ix_chunks_content_fts`）。
- 【测】`tests/test_agent_paper_tools.py:201-247` `test_search_chunks_hybrid_fuses_literal_and_fts`：
  构造 "fraud detection" 非连续子串，**literal 返回 `[]`，hybrid 返回 1 条且
  `retrieval_source == "postgres_fts"`、`score is not None`**。→ 项目自己的测试已证明
  "只靠 literal 会漏、hybrid 能救回"。
- 【测】`tests/test_agent_paper_tools.py:276-329` 覆盖单路失败降级 / 全路失败抛错。
- 【代】但这些能力的**唯一触发路径是模型在 tool_call 里写 `mode="hybrid"`**；主链路无默认、
  无回退、无引导。B-2 已验证 `fts_or_enabled=False`（开关默认关，禁止改）。
- 【不可观测】快照无 mode → "利用率"无法量化。

### Q3 查询失败后是否有合理的模式回退？

**结论：`/agent/query` 完全没有；`/agent/research` 有一处确定性 hybrid 补检，但不在评估链路。**

- 【代】`research_agent.py:248-332` 主循环**不检查 `output` 是否为空**、不因空结果改写查询或换模式；
  工具结果只是原样追加到 messages。Q1 的那句 description 是**给模型的自然语言建议**，不是代码。
- 【代】`/agent/research`：`research_supplement.py:17` `SUPPLEMENT_MODE="hybrid"`、
  `research_graph.py:381-424` 的 `evidence_judge` → `supplement` 分支，触发条件是
  *quote coverage 不足* 且 `supplementary_searches < 1`，**不是"search_chunks 返回空"**；
  且 `research_supplement.py:72` 的 query 仍是 `model/dataset/results` 单词。
- 【测】`tests/test_research_agent.py` 全部用例覆盖的是**预算/异常/收尾**，**没有任何用例断言
  "search_chunks 返回空 → 自动换模式重试"**（该行为不存在）。
- 【不可观测】快照无 output 内容 → "多少次空结果、其中多少次被回退"无法统计。

### Q4 Evidence Collector 是否先到先得？

**结论：是，明确的实现。**

- 【代】`evidence.py:34` 外层 `for result in results`（`tool_results` 顺序，由
  `research_agent.py:305-307` 决定）、`:50` 内层 `for candidate in candidates`（单次输出顺序）。
  literal 下单次输出顺序 = `document_id, chunk_index, id`（`chunk_search_repository.py:123-127`），
  即**文档/页顺序**。
- 【探】D1：result#1 给 2 条无关首页 chunk、result#2 给目标 chunk 101，`max_evidence=2`
  → 选中 `[9001, 9002]`，**目标 101 未入选**（池满后第 2 个 result 根本没被读）。
- 【探】D5：单次输出 15 条 + 后续 result 的目标 999 → 截断到 10 条，**999 未入选**。

### Q5 低质量证据能否挤占高价值证据的位置？

**结论：能，且结构上无法避免——Collector 没有任何质量信号。**

- 【代】`evidence.py:55-58` 只从 candidate 取 6 个字段；`SearchResult.score` 与
  `retrieval_source`（`schemas/search.py:21-27`）**被丢弃**；`AgentEvidence`（`evidence.py:8-18`）
  无 score/rank 字段、`extra="forbid"`。→ 无排序依据，纯先到先得。
- 【代】literal 分支 score 恒为 `1.0`（`chunk_search_repository.py:121`），即便保留 score，
  单路 literal 内也无区分度；fts 分支才有 `ts_rank`。
- 【探】D1 即"2 条低质量证据挤掉 1 条目标证据"的可执行复现。
- 【可观测、非因果】探针 2 §5：**26 个 case 处于"证据池恰满 10 条且锚点未全命中"**
  （如 `c1-003`、`c1-004`、`c2-007`）。这是与"挤占"**一致的现象**，但因快照不记录 chunk 内容/
  质量/返回顺序，**不能判定这 26 例的成因就是挤占**。

### Q6 同一文档或同一页面是否存在重复证据？

**结论：同一 chunk 去重；同一文档不同 chunk、同一页不同 chunk 均不去重。**

- 【代】去重键 `(document_id, chunk_id)`（`evidence.py:65`）；`evidence_matrix.py:141-150`
  用同一键。
- 【探】D2：同 `document_id=31`、`page=3` 的 3 个不同 chunk → **3 条全部保留**。
- 【探】D3：完全相同的 `(31, 301)` 两次 → 去重为 1 条。
- 【测】`tests/test_agent_evidence.py:93-105` `test_deduplicates_evidence` 只覆盖
  "完全相同 chunk 重复"这一种情形，**没有同页/同文档不同 chunk 的用例**。
- 【边界】是否算"重复"取决于定义：近重复正文/同页多 chunk 会各占一个名额，但内容级近重复
  需要正文相似度判定（本轮禁止引入 Embedding/语义服务，故不提议）。

### Q7 证据池满后是否还有机会补充关键证据？

**结论：`/agent/query` 没有；`/agent/research` 有受限补检。**

- 【代】`evidence.py:73-74` `if len(evidence) >= max_evidence: return evidence`——**立即返回**，
  后续 `results` 不再遍历；`api/agent.py:159` 单次调用、无循环、无补检。
- 【代】`/agent/research` 补检：`research_supplement_node.py:28-89` 把 `state["evidence"]`
  与新池合并（可超过 10），但受 `supplementary_searches >= 1` 跳过（`:15`）、
  `max_tasks=3`（`research_graph.py:394`）、共享工具预算（`:34`）三重约束，且**不在 M6-C 链路**。
- 【探】51/90 case 的 `evidence` 恰为 10 条（池满），其中 26 个锚点未全命中（见 Q5）。
- 【探】D1/D5 是"池满后目标证据被丢弃"的直接复现。

### Q8 工具调用预算是否被低收益检索消耗？

**结论：预算确实在大量 case 里被耗尽，但"多少次属于低收益检索"不可观测。**

- 【代】`tool_executor.py:114-116` **首次调用无论是否合法都占预算**；`:99-104` 预算满后返回
  `limit_exceeded`（不执行 handler）；`research_agent.py:324-329` 一旦出现即转 `forced_answer`。
  → 空结果调用、非法参数调用、重复查询都与成功检索**等价消耗** 1 次预算，无差别计价。
- 【探 2 §2】全部 `tool_calls` 状态分布：`success 851 / limit_exceeded 154 / execution_error 9 /
  invalid_arguments 2`；**72/90 case 至少含 1 个 `limit_exceeded`**（分布 0:18, 1:16, 2:40,
  3:7, 4:8, 5:1）。
- 【探 2 §3】`forced_answer` 共 **38** 个 case，其中 **34** 个含 `limit_exceeded`。
- 【测】`tests/test_research_agent.py:124-160`（`test_agent_enforces_tool_limit`）、
  `:162-210`（批内撞墙协议一致）、`:223-235`（模型轮数上限）证明"预算耗尽→强制收尾"；
  **没有用例覆盖"空结果检索不应与有效检索等价计价"**。
- 【不可观测】快照无 `output`、无 `arguments` → 无法区分哪些调用返回空、哪些是同义重复查询。
  因此**只报告"预算被耗尽"这一事实，不把 154 次 `limit_exceeded` 归因于低收益检索**。

### 4.9 可观测量化汇总（全部来自冻结快照 + 只读复现）

| 量 | 值 | 来源 |
|---|---|---|
| M6-C 90 题端点 | `query` 90 / `research` 0 | 探针 B、`harness.py:746` |
| 冻结快照 `tool_calls` 字段 | 仅 name/status/elapsed_ms/error_type | 探针 A |
| status 分布 | completed 8 / partial_evidence 44 / **forced_answer 38** | 冻结快照 |
| `limit_exceeded` 总条数 | 154（72/90 case 命中） | 探针 2 |
| forced_answer 且含 limit_exceeded | 34 / 38 | 探针 2 |
| evidence == 10（池满） | 51 / 90 | 探针 2 |
| 池满且锚点未全命中 | 26 | 探针 2 |
| 官方 retrieval micro | **64/118 = 0.5423728814** | `metrics.py:382-416`、冻结报告 |
| 探针朴素集合口径 | 62/118 = 0.525424（**口径差异，不引用**） | 探针 2 |

---

## 5. 最小整改方案（阶段三）

### 5.0 排序方法与禁止项映射

按「预期收益 ↓ / 修改范围 ↑ / 回归风险 ↓」排序。**所有方案先过一遍禁止项闸门**：

| 禁止项 | 本方案集的处理 |
|---|---|
| 不引入 Embedding / 向量 / 外部语义服务 | 全部方案不使用 |
| 不修改冻结的 P0-4 基线 | 冻结快照/题集/人审/Manifest 一律只读（§7 校验） |
| **不擅自修改工具预算** | 不改 `AGENT_MAX_TOOL_CALLS`、单批上限、轮数、token 预算 |
| **不修改 FTS OR 开关默认值** | `fts_or_enabled` 保持 `False`，不触碰 |
| 不调用付费模型 | 本轮无；R2-alt 明确标注"需付费评估、本轮禁止" |
| 不提交 / 不推送 | §7 已核对 |
| 不顺手重构无关模块 | 不动 `/agent/research`、Evidence Matrix、Prompt 之外的模块 |
| 优先不改 Schema / 不改公共 API | **R1 严格满足**；R2 保持 API 结构但改检索语义 |

### 5.1 P0（配套前置，非整改）：启用已有的最小检索遥测

- **性质**：不是整改，是"让整改效果可诚实量化"的观测前置。**零生产代码改动**。
- **原始缺陷**：§3.9 观测缺口 —— 无 mode/query_reference/limit/returned_chunk_ids，
  导致 Q1/Q2/Q3/Q8 的严重程度无法从冻结数据量化，也无法对 R1/R2 做归因。
- **修改位置**：**无需改代码**。B-0 已交付 `app/evaluation/agent_quality/retrieval_trace.py`
  （`TraceCollector` / `trace_context` / `TraceSink` / `query_reference()`），并在
  `tool_executor.py:60,87-91`（`on_tool`）与 `search_orchestrator.py`（`on_fusion`）接好
  **`trace_sink=None` 默认关闭**旁路。只需在**新的评估运行**里注入 collector 即可。
- **预期改善指标**：不直接改善 recall；使 `mode` 分布、空结果次数、每次调用返回 chunk id
  成为可测字段。**历史快照不变**（默认关闭，只影响未来 run）。
- **可能的副作用**：query 默认脱敏（`qr-<sha256[:12]>`）；不改 API 返回字段；`TraceSink` 吞异常。
- **Token / 延迟 / DB 负载**：零额外 DB 查询、零额外 token；旁路 JSONL 写入有极小 I/O。
- **测试方案**：已有 `tests/test_b0_retrieval_trace.py`（31 项，含多 collector 隔离、
  默认脱敏、默认关闭、sink 不抛异常）。集成：新评估 run 的快照里出现 `retrieval_traces`
  且 `query_reference` 非空、`mode` 分布可统计。

### 5.2 R1（首轮推荐）：Collector 两阶段收集 + 确定性择优

- **原始缺陷**：Q4 先到先得、Q5 低质量挤占、Q6 同页/同文档近重复占位、Q7 池满不补充；
  根因是 `evidence.py` 边收边 `return` + 丢弃 `score`/`retrieval_source`。
- **修改位置**：**仅 `app/agent/evidence.py` 的 `collect_evidence()`**（单一纯函数）。
  不改 `AgentEvidence` 字段、不改任何调用方签名、不改 SQL、不改工具返回、不改公共 API。
- **最小改法**（确定性、无 Embedding、无新依赖）：
  1. 第一阶段：遍历全部 `results` 收集去重候选（保留去重键 `(document_id, chunk_id)` 不变），
     **去掉 `len(evidence) >= max_evidence` 的早退**；同时从 `candidate` 里读取（但不写入
     `AgentEvidence`）`score` 与 `retrieval_source` 作为**临时排序键**。
  2. 第二阶段：确定性排序 —— `score DESC`（fts/hybrid 有效；literal 恒 1.0 时退化为并列）→
     **文档多样性 round-robin**（同一 `document_id` 不连续占满名额）→ **页码分散** →
     稳定兜底键 `(document_id, chunk_id)` 保证可复现；再取前 `max_evidence=10`。
  3. `max_evidence` 默认值、去重语义、返回类型、`page_end < page_start` 过滤、
     失败/非法结果跳过规则**全部保持不变**。
- **预期改善指标（只给方向与测法，不给数值）**：
  - 主指标：*Agent Collected Evidence Recall*（冻结 `0.542`）方向 ↑；
  - 过程指标：池满未全命中 case 数（当前 26）方向 ↓；单 case 证据的文档/页集中度方向 ↓；
  - 护栏指标：`citation_validity`、`answer_completeness(人审)`、`behavior_accuracy_auto`、
    `false_abstention` 不得退化。
  - **测量方法**：需在**新评估运行**（涉及付费模型，须单独批准）或离线 replay 上复测；
    本轮**不实施、不宣称提升**。
- **可能的副作用**：`evidence[]` 数组**顺序变化** → 已核实 `audit_answer_citations`
  （`answer_citations.py:263-278`）与 `cited_document_ids`（`harness.py:728`，`sorted()`）
  只做集合匹配，**不依赖顺序**，故引文核验正确性不受影响；但 `/agent/research` 的
  `evidence_matrix.py:153` 取 `candidates[0]["title"]` 会随顺序变化（该链路不在 M6-C 内，
  需在集成测试里固定预期）。影响面：`collect_evidence` 生产调用点 3 处
  （`api/agent.py:159`、`research_retrieval.py:44`、`research_supplement_node.py:63`）+ 2 个脚本。
- **Token / 延迟 / 数据库负载**：**零额外 DB 查询**（只处理已在 tool output 里的候选）；
  **零额外 token**（不改 messages/prompt）；延迟为纯内存 `O(n log n)`，n ≤ 各次工具返回条数之和
  （快照实测单 case 工具调用 ≤15 次 × `limit≤5` ⇒ n 为几十量级，μs 级）。
- **是否改变现有检索语义**：**不改变**任何检索 SQL / 模式 / 排序 / 工具返回；改变的是
  **证据池入选规则**（这正是整改目标）。不改变去重键、不改变 `max_evidence` 上限。
- **单元测试方案**（新增 `tests/test_agent_evidence_ranking.py`，纯函数、无 DB）：
  ① 先到先得反例转命中（D1 场景：目标 chunk 应入选）；② 池满后后续 result 的有效候选参与
  择优（D5 场景）；③ `score` 高者优先；④ 同文档超额时 round-robin 生效；⑤ 同页不同 chunk
  去重语义不变（与 `test_agent_evidence.py` 现有约束兼容）；⑥ 完全相同 `(doc,chunk)` 仍去重；
  ⑦ `max_evidence=1/2/10` 边界；⑧ 失败/非法结果不占名额；⑨ **`AgentEvidence` 字段集合与
  `AgentQueryResponse.evidence` schema 逐字段一致**（守住公共 API）；⑩ 相同输入两次结果
  逐项相等（确定性）。
- **集成测试方案**（用户 WSL 执行）：`docurag_test` 造"首页多条无关 + 深页 1 条目标"的语料，
  经 `/agent/query`（mock LLM）比对 `evidence` 集合与 `citation_audit`；另用
  `tests/test_agent_api.py` 既有链路做回归；B-0 的 `collect_evidence()` 离线脚本
  （`scripts/compare_agent_literal_hybrid.py`）作为只读对照。
- **回归风险**：低（单点纯逻辑、可用开关 `evidence_ranking_enabled=False` 默认关闭以做 A/B，
  与 B-2 的开关惯例一致）。

### 5.3 R2（第二轮候选）：literal 空结果的代码级模式回退

- **原始缺陷**：Q1/Q2/Q3 —— 默认 literal 且零回退，B-0 已证 `B/literal` 83.90% 零结果、
  `C` 组三模式全 0。
- **修改位置**：`app/agent/paper_tools.py:173-188` 的 `search_chunks_handler`：当
  `args.mode == "literal"` 且返回 0 条时，用**同一 query / document_id / limit** 追加一次
  `fts` 或 `hybrid`，把结果作为**同一次工具调用**的 output 返回。
- **预期改善指标**：空结果调用的"有效证据产出率"方向 ↑；不预先承诺 recall 提升幅度
  （B-2 已证 FTS AND 对多词查询同样零结果，故对 C 组可能无效，必须实测）。
- **可能的副作用**：**改变单次 `search_chunks` 的检索语义**（literal 请求可能返回
  `postgres_fts` / RRF 结果）；`retrieval_source` 变化会影响 `answer_citations` 之外的
  任何依赖来源标注的逻辑；同一 query 在"回退"与"模型显式 fts"下可能重复计费预算。
- **Token / 延迟 / DB 负载**：零额外 token；**每个空结果 literal 调用追加 1 路 FTS
  （hybrid 回退则 2 路 + RRF + ts_rank）**，DB 查询数与延迟上升；具体总量取决于实际调用分布，
  而**该分布不可从冻结快照观测**，故不估具体倍数。
- **是否改变现有检索语义**：**是**（必须如实标注），且违背 §5.0「优先不改公共 API/语义」的
  偏好分级，故排在 R1 之后。
- **测试方案**：单测（空结果触发回退、非空不触发、document_id/limit 透传、双路失败降级、
  预算只计 1 次、输出仍为 `list[SearchResult]` 保证 `collect_evidence` 不静默丢弃）；
  集成（真实 PG 测空结果率下降幅度 + 护栏：无关比、P95 不得破 B-2 已冻结的阈值）。
- **前置依赖**：必须先做 P0（否则无法知道有多少 literal 空结果），且需用户单独批准。

### 5.4 R2-alt（第二轮候选）：Prompt / 工具说明的模式策略

- **修改位置**：`research_agent.py:28-37` `SYSTEM_PROMPT` 与/或 `paper_tools.py:212-216`
  description。
- **判定**：改 Prompt 会影响**所有回答行为**，且效果**只能靠付费模型评估运行验证**
  （本轮禁止调用付费模型）。因此**列为候选、不纳入首轮**，需新任务书单独批准。
- 影响：零 DB、零代码语义变化，但 token 略增（system prompt 变长），且答案分布可能整体漂移。

### 5.5 明确排除（不在任何轮次）

| 项 | 排除理由 |
|---|---|
| 提高 `SearchChunksArgs.limit` 上限 | 禁止项边界；B-0 已证深页非瓶颈，提 limit 只增 token/延迟 |
| 提高 `max_evidence` 上限 / 改工具预算 | **禁止项**：不擅改工具预算；且需评估 token 成本 |
| 改 `fts_or_enabled` 默认值 | **禁止项** + B-2 未通过护栏（无关比 +0.8117、P95 2.34–2.96×） |
| `/agent/research` / Evidence Matrix / 补检节点 | 不在 M6-C 评估链路；改它不影响 0.542，属顺手重构（禁止） |
| Embedding / 向量库 / 外部语义检索 | **禁止项** |
| 回写历史 B-0 manifest / 冻结物 | 禁止项；历史只读审计丢失事实保留 |

### 5.6 方案对照矩阵

| 维度 | P0 遥测 | **R1 Collector 择优** | R2 空结果回退 | R2-alt Prompt |
|---|---|---|---|---|
| 预期收益 | 间接（可观测性） | **高（直击 0.542 瓶颈）** | 中（且不可预量化） | 未知（需付费评估） |
| 修改范围 | 0 行生产代码 | 1 个纯函数 | 1 个 handler | 2 处字符串 |
| 回归风险 | 极低 | 低 | 中 | 中高（答案分布） |
| 改公共 API | 否 | **否** | 否（结构） | 否 |
| 改检索语义 | 否 | **否** | **是** | 否 |
| 额外 DB 负载 | 0 | **0** | +1~2 路/空结果 | 0 |
| 额外 Token | 0 | **0** | 0 | 略增 |
| 延迟 | 极小旁路 I/O | μs 级内存排序 | +SQL 往返 | 0 |
| 需付费模型验证 | 否（但新 run 需要） | 是（须单独批准） | 是 | **是** |
| 本轮是否实施 | 否 | **否（推荐待批准）** | 否 | 否 |

---

## 6. 对照实验设计（第四阶段准备，**未执行**）

> 用户第四阶段要求："审计完成后先形成整改方案，暂不自动修改生产代码，等待确认后……"。
> 以下为**批准后的执行蓝图**，本轮一步未跑。

1. **先编写失败测试**：按 R1 §5.2 的 10 项单测落成 `tests/test_agent_evidence_ranking.py`，
   在**不改 `evidence.py`** 的前提下运行，确认因目标缺陷失败（预期 ① ② ③ ④  FAIL）。
2. **确认测试因目标缺陷失败**：保留失败输出作为取证。
3. **实施最小代码修改**：只改 `evidence.py`；加 `evidence_ranking_enabled=False` 开关做 A/B。
4. **针对性测试**：新单测转绿 + `tests/test_agent_evidence.py` 既有 6 项回归全绿。
5. **全量测试**：`.venv/bin/python -m scripts.run_tests`（WSL，用户执行）；隔离单测 +
   pytest 回归 + 静态编译。
6. **检查 Git diff 与冻结文件哈希**：确认 `M6-B snapshot 00ed2cdbac5a3314`、
   `v2 dataset bcea2a7973b84b9b`、`M6-C manifest 8861ace58903d175`、
   `human.csv 35731456515575e9` 逐项不变；确认未提交未推送。
7. **更新整改文档**：在本文件追加 §9「实施与验收记录」（仅在批准后）。

**预注册护栏（实验前冻结，任一破线即关开关）**：新评估运行里
`citation_validity` / `answer_completeness(人审)` / `behavior_accuracy_auto` /
`false_abstention` 不退化；`evidence[]` schema 逐字段不变；Control 与 Treatment 使用
**独立 run_id**、相同题集/语料/预算配置；`agent_quality_claim` 在无实测数据前恒为 False。

---

## 7. 本轮交付物与冻结物校验

**本轮唯一新增文件**：`docs/p1-1-agent-retrieval-remediation.md`（本文件）。
**未修改任何 `.py` / 冻结产物 / 评估结果**；只读探针脚本位于系统临时目录
（`%TEMP%/c_audit_probe.py`、`c_audit_probe2.py`），不构成项目交付物。

| 冻结产物 | sha256[:16] | 状态 |
|---|---|---|
| `evaluation/results/agent_quality_aq-20261123-192908.json` | `00ed2cdbac5a3314` | 未变 |
| `evaluation/questions/v2/agent_quality_v2.json` | `bcea2a7973b84b9b` | 未变 |
| `evaluation/results/agent_quality_m6c_manifest.json` | `8861ace58903d175` | 未变 |
| `evaluation/results/agent_quality_aq-20261123-192908.human.csv` | `35731456515575e9` | 未变 |

`git status --porcelain` 95 项（均为历史未提交文件，非本轮改动），`HEAD = 20ce209`，
**未提交、未推送**。B-2 结论保持：`fts_or_enabled=False`，生产行为未变。

---

## 8. 停止点

**阶段一 / 二 / 三已完成，阶段四（整改实施）未启动。** 现在停止，等待你确认：

- 是否批准 **P0（启用已有遥测）+ R1（Collector 择优）** 作为第一轮整改；
- 是否批准后续为验证效果所需的**新评估运行**（涉及付费模型，须单独授权）；
- 或对 §5 的方案排序 / 排除项提出调整。

在获得批准前：不改生产代码、不连库、不调模型、不动冻结物、不提交不推送。

---

## 附录 A：只读探针复现口径（数字可复现）

探针为纯读 + 纯函数调用，输入仅 `agent_quality_aq-20261123-192908.json`、
`agent_quality_v2.json` 与 `app/agent/evidence.py`，**不写任何项目文件**。

```python
# A. 快照可观测字段 — 期望 {name,status,elapsed_ms,error_type}，无调用参数
keys = set().union(*[set(t) for c in cases for t in c.get("tool_calls", [])])
# B. 题集端点 — 期望 {'query': 90}
Counter(c["endpoint"] for c in ds["cases"])
# C. 默认值 — SearchChunksArgs(query="x").mode == "literal"; limit=6 抛 ValidationError
# E. SYSTEM_PROMPT 不含 hybrid/fts/literal/mode；工具 description 含 "Use hybrid ..."
# 官方 recall（保留重复）：64/118
hit = sum(sum(1 for cid in c["expected_chunk_ids"]
              if cid in {e["chunk_id"] for e in c["evidence"]}) for c in cases)
# 预算/池占用：limit_exceeded=154、72/90 case 命中、forced_answer=38(其中34含limit)、
#             evidence==10 的 case=51、池满且锚点未全命中=26
```

`collect_evidence` 行为复现（D1/D2/D3/D4/D5）用 `ToolExecutionResult` 构造 6 字段候选，
直接调用 `collect_evidence()`；全部结果见 §4 各条【探】标注。

## 附录 B：代码位置索引（按文件）

| 文件 | 关键行 | 内容 |
|---|---|---|
| `app/agent/tool_schemas.py` | 77-101 | `SearchChunksArgs`（mode/limit 默认） |
| `app/agent/paper_tools.py` | 72-147 / 173-188 / 209-220 | hybrid RRF / handler / description |
| `app/agent/tool_registry.py` | 64-79 | `definitions()` |
| `app/agent/research_agent.py` | 28-47 / 116-332 | Prompt / 主循环 / forced_answer |
| `app/agent/tool_executor.py` | 25-42 / 54-116 / 94-177 | 结果结构 / 预算 / 执行 |
| `app/agent/evidence.py` | 8-18 / 21-76 | `AgentEvidence` / `collect_evidence` |
| `app/agent/evidence_matrix.py` | 105-172 | Evidence Matrix（research 链路） |
| `app/agent/research_planner.py` | 122-168 | 硬编码 `mode="literal", limit=5` |
| `app/agent/research_supplement.py` | 17 / 65-78 | `SUPPLEMENT_MODE="hybrid"` |
| `app/agent/research_retrieval.py` | 18-57 | retrieve 节点 `max_evidence=10` |
| `app/agent/research_supplement_node.py` | 12-106 | 补检合并（最多 1 轮） |
| `app/agent/research_graph.py` | 193-289 / 316-343 / 381-424 | 工作流 / matrix_node / judge |
| `app/agent/answer_citations.py` | 256-278 / 298 | 集合匹配，不依赖顺序 |
| `app/api/agent.py` | 126-147 / 150-218 | 装配 / `/agent/query` / `collect_evidence` |
| `app/schemas/agent.py` | 19-26 | `AgentToolRecord`（字段缺口） |
| `app/schemas/search.py` | 8-31 | `SearchResult`（含 score，被丢弃） |
| `app/services/chunk_search_repository.py` | 41-147 | SQL / 排序键 / `fts_or_enabled` |
| `app/services/search_service.py` | 16-24 / 60-68 | 开关透传 / mode 默认 |
| `app/core/config.py` | 64-73 | 预算常量 |
| `app/evaluation/agent_quality/harness.py` | 664-729 / 732-747 | query/research 快照投影 |
| `app/evaluation/agent_quality/metrics.py` | 382-416 | `aggregate_retrieval`（0.542 口径） |
| `app/evaluation/agent_quality/retrieval_trace.py` | 全文 | 已有最小遥测（P0 复用） |
| `tests/test_agent_evidence.py` | 93-124 | 去重 / `max_evidence` 既有测试 |
| `tests/test_agent_paper_tools.py` | 201-329 | hybrid 有效性与降级测试 |
| `tests/test_agent_tool_schemas.py` | 39-66 | 非法 mode / limit 上限 |
| `tests/test_research_agent.py` | 124-235 | 预算 / forced_answer |
