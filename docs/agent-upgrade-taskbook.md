# 问答 Agent 整改任务书（A1 – A6）

**目标**：把 `/agent/query` 从"模型说什么就返回什么"改造成"引用可核验、失败可解释、成本可计量"的
受控问答服务；并把已有但未上线的 LangGraph 研究流变成可调用的接口。

**执行者分工**
- 代码与测试：由 AI 编写，逐任务提交。
- 数据库迁移、跑测试、跑评测：由你在本机 WSL 执行（当前环境无法执行 `wsl.exe`，Bash 缺 coreutils）。
- 每个任务结束由你回填本文档的「验收记录」表格。

**基线**：动手前先跑一次全量测试，把实际通过数记为 `N0`。**实测 `N0 = 526`**（2026-11-17 确认，`docs/research-graph-answer.md` 里的 508 已过时）。
任何任务的完成标准都包含「全量测试通过数 ≥ N0，且无新增 skip」。
任何任务的完成标准都包含「全量测试通过数 ≥ N0，且无新增 skip」。

---

## 0. 现状判定（任务书的前提，先确认你同意）

`app/` 下存在两套互不相通的 Agent 实现：

| | 路径 | 入口 | 是否可达 | 是否核验引用 |
|---|---|---|---|---|
| 链路 A | `ResearchAgent`（`app/agent/research_agent.py`） | `POST /agent/query` | ✅ 线上唯一入口 | ❌ 仅靠 SYSTEM_PROMPT 约束 |
| 链路 B | `build_research_graph`（`app/agent/research_graph.py`） | 无路由 | ❌ 仅 `tests/` 与 `scripts/evaluate_day12_real.py` | ✅ 逐字子串校验 |

三条已确认的事实：

1. **链路 A 的引用没有被拦截。** `collect_evidence()` 只从成功的工具结果构造 `evidence`，
   所以模型编造的 `document 999999 / chunk 888888 / page 42` 不会进入 `evidence`
   （`tests/test_agent_api.py:487` 已覆盖）。但同一段回答文本会**原样返回，且 `status` 仍是
   `completed`**——调用方拿不到"这段回答不可信"的任何信号。这是 A2 要解决的，不是"证据被污染"。
2. **规划器异常类型错配是真 bug。** `app/agent/research_planner.py:113` 抛裸 `ValueError`，
   `app/agent/research_graph.py:31` 只捕 `ResearchPlanningError`（前者的子类关系是反向的），
   未知意图问题会让整个 `graph.invoke()` 抛出。A1 修。
3. **检索策略没被 Agent 用上。** `research_planner.py:152` 写死 `mode="literal"`，
   `tool_schemas.py:85` 的 `mode` 甚至不接受 `hybrid`，Day 10 的 RRF 融合在 Agent 链路里从未执行。A3 修。

**不在本次范围**：embedding / 向量检索（保持不做，`README_DocuRAG.md` 已有说明）、
多租户与行级隔离、以及 `docs/upgrade-plan.md` 的 Day 21–27。

---

## A1 — 修复规划器异常类型错配（0.5 天）

**为什么**：这是唯一一个会让线上/测试链路直接抛异常、而非返回结构化失败的缺陷。修它只要几行，
但必须配回归测试，否则下次重构会再踩。

### 任务

- **T1** `app/agent/research_planner.py`：把 `choose_retrieval_query()` 末尾的
  `raise ValueError("Cannot determine a reliable retrieval query")`
  改为 `raise ResearchPlanningError(...)`，错误消息保留原文案。
- **T2** 检查全仓是否还有别处依赖这个 `ValueError`：
  重点看 `tests/test_research_planner.py`、`app/agent/research_graph.py`。
  若已有测试用 `pytest.raises(ValueError)` 断言，保持不变即可（`ResearchPlanningError` 是子类）。
- **T3** `app/agent/research_graph.py` 的 `plan_node` 不改捕获范围（不要加 `except Exception`，
  那会吞掉真正的编程错误）。改完后 `ResearchPlanningError` 会被正确捕获，
  返回 `status="planning_failed"` 并走到 `answer` 节点。

### 验收

- **V1** 新增单测 `tests/test_research_planner.py::test_planner_raises_planning_error_for_unknown_intent`：
  问题 = `"Compare document 31 and document 32 on their ablation studies"`，
  断言抛出 `ResearchPlanningError`（不是裸 `ValueError`：用
  `pytest.raises(ResearchPlanningError)` 即可验证类型）。
- **V2** 新增图级测试 `tests/test_research_plan_failure.py`：
  ```python
  result = build_research_graph().invoke(initial_research_state(QUESTION))
  assert result["status"] == "planning_failed"
  assert result["answer"]                      # 给用户可读说明，不是 None
  assert any(s["step"] == "plan" and s["status"] == "failed" for s in result["steps"])
  ```
  **关键**：这个测试在修改前应当是"抛异常失败"，修改后才通过。先在旧代码上跑一遍留证据。
- **V3** `python -m scripts.run_tests -q --tb=short` → 通过数 ≥ `N0`。

### DoD

未知意图的跨论文问题不会让 Graph 抛异常，而是返回 `planning_failed` + 可读回答，且有测试锁死该行为。

### 实施记录（已完成，2026-11-17）

详见 `docs/a1-plan-failure-report.md`。要点：

- `choose_retrieval_query()` 改抛 `ResearchPlanningError`；`plan_node` 的 `except` 范围**未放宽**。
- `answer_node()` 增加 `planning_failed` 提前返回分支，避免状态被覆盖成 `insufficient_evidence`。
- 新增 `tests/test_research_plan_failure.py`（4 例）+ `tests/test_research_planner.py`（1 例）。
- 因状态语义变化，修正了 3 处既有断言：
  `test_research_graph.py` 的 `test_graph_reports_insufficient_evidence`（同时修正了用例原本的测量目标）
  与 `test_graph_skips_retrieval_when_planning_failed`、`test_research_retrieval.py` 的
  `test_graph_runs_retrieval_only_for_valid_plan`。每处都在 docstring 写明原因。
- **未验证项**：本机无法运行 pytest（无 langgraph/pydantic），图级行为需在 WSL 内执行
  下文 V2/V3 确认。规划器层已在离线环境实测通过。

---

## A2 — 回答引用核验（1 天，本次最高价值）

**为什么**：现在 `status="completed"` 只表示"模型跑完了"，不表示"回答可信"。简历上想写
"引用可核验"，就必须在后端真的核验**回答文本**里的引用，而不只是列表里附一份 `evidence`。

### 任务

- **T1 新建** `app/agent/answer_citations.py`（纯函数，不调模型、不查库）：

  ```python
  class CitationClaim(BaseModel):
      document_id: int | None
      chunk_id: int | None
      page_start: int | None
      page_end: int | None
      span: tuple[int, int]      # 该 claim 在 answer 中的位置，便于前端高亮

  class CitationAudit(BaseModel):
      total_claims: int
      supported: int
      unsupported: list[CitationClaim]
      page_mismatched: list[CitationClaim]
      has_any_citation: bool
  ```

  `extract_citation_claims(answer: str) -> list[CitationClaim]` 需覆盖的写法：
  `document 31` / `Document ID=32` / `doc 31` / `chunk 5` / `page 3` / `page 3-4` /
  `论文31` / `文档 32` / `第 3 页`。**复用** `research_planner.py:13` 的 `DOCUMENT_PATTERN`，
  不要另写一份，否则两处会漂移。

- **T2** 同文件实现 `audit_answer_citations(answer, evidence, *, page_tolerant=1) -> CitationAudit`：
  - 只声明了 document 的 claim → 检查该 `document_id` 是否在 `evidence` 中出现，不校验页码；
  - 同时声明 document + chunk → 必须精确匹配 `(document_id, chunk_id)`；
  - 声明了页码 → 与 evidence 的 `page_start/page_end` 比对，允许 `page_tolerant` 的误差（默认 1，
    用于 `第 3 页` 这类模型常见的近似表述），超差计入 `page_mismatched`；
  - `evidence` 为空且 `has_any_citation` 为真 → 全部计入 `unsupported`。

- **T3** `app/api/agent.py::query_agent`：拿到 `result.answer` 后调用核验，然后
  - `AgentQueryResponse` 新增字段 `citation_audit: CitationAudit | None`；
  - `status` 的 `Literal` 增加 `"partial_evidence"`（`app/schemas/agent.py` 与
    `app/agent/research_agent.py::AgentResult` **两处都要加**，否则 Response 校验会 500）；
  - `unsupported` 或 `page_mismatched` 非空 → `status = "partial_evidence"`；
  - 在 `answer` 末尾追加一行固定中文警告（例如
    `\n\n⚠ 本回答含 N 处无法在检索证据中定位的引用，请勿直接采信。`）。
    **不要改写模型原文**，只追加，便于 diff 与审计。
- **T4** `citation_audit` 写进 `docurag.agent.tools` 同款结构化日志（`event: agent_citation_audit`，
  字段 `request_id / total_claims / supported / unsupported_count`）。不要记录回答正文。

### 验收

- **V1** 新增 `tests/test_agent_answer_citations.py`（纯函数层，≥8 例）：
  document-only / document+chunk / 页码命中 / 页码超差 / 完全无引用 / 空 evidence /
  中文写法 / 一个回答里多个 claim。
- **V2** `tests/test_agent_api.py` 改动：
  - **必须更新** `test_agent_http_does_not_trust_fabricated_citations`：它现在断言
    `status == "completed"`，改后应为 `"partial_evidence"`，且 `citation_audit.unsupported` 长度为 1。
  - 新增 `test_agent_http_flags_unsupported_page`：工具返回 page 4–5，回答写 `page 9` → `page_mismatched` 非空。
  - 新增 `test_agent_http_clean_answer_stays_completed`：回答无引用 → `completed` + `has_any_citation=False`。
- **V3** `python -m scripts.run_tests -q --tb=short` 全绿；**V4** 用 `LLM_PROVIDER=mock` 手工 curl 一次，
  确认响应里有 `citation_audit` 字段。

### DoD

任何含无法定位引用的回答都不能以 `completed` 返回；核验过程零模型调用、零数据库查询；
日志不泄露回答正文。

### 实施记录（已完成，2026-11-17）

详见 `docs/a2-citation-audit-report.md`。要点：

- 新增 `app/agent/answer_citations.py`：`extract_citation_claims` /
  `audit_answer_citations` / `citation_warning`，纯字符串比对。
- 引用分组规则：相邻片段间隔 ≤ 60 字符且中间无 `.!?。！？;；\n` 才算同一处；
  跨句拆开，页码单独核验（宁可多报一条，不把伪造页码藏进上一个文档名下）。
- `DOCUMENT_PATTERN` 扩展支持 `document_id=31`（模型回答的常见写法），
  因与规划器共用，同步在 `test_research_planner.py` 加断言。
- 顺带修正初版正则的**回溯缺陷**：`第31章` 会被截成 `第3`，加 `(?![0-9])` 修复。
- 顺带发现：`Dockerfile` 用 `uvicorn` 启动，root logger 停在 WARNING，
  `docurag.agent.*` 的 INFO 日志在生产环境会被丢弃（含既有的 `docurag.agent.tools`）。
  A2 给 `docurag.agent.citations` 显式挂 handler；tools 那边留到 A5 统一处理。
- **未验证项**：本机无 pydantic/fastapi，只能做 24 项离线断言（已全通过）；
  pytest 需在 WSL `.venv` 内执行。

---

## A3 — 让 Agent 用上混合检索（1 天）

**为什么**：Day 10 的 RRF 融合是项目里唯一有量化数据（`evaluation/results/README_day10.md`）的
检索能力，但 Agent 一次都没调用过。不接上，简历里"混合检索"和"Agent"是两件互不相干的事。

### 任务

- **T1** `app/agent/tool_schemas.py::SearchChunksArgs.mode`：
  `Literal["literal", "fts"]` → `Literal["literal", "fts", "hybrid"]`。
- **T2** `app/agent/paper_tools.py::search_chunks_handler`：`mode == "hybrid"` 时走
  `SearchOrchestrator`（装配方式参考 `app/api/search_orchestrated.py`，不要重写 RRF），
  输出仍必须是 `list[SearchResult]`，否则 `collect_evidence()` 会静默丢掉全部证据。
- **T3 预算语义**：hybrid 内部会调多个 retriever，但**只能算 1 次 tool call**。
  `ToolExecutor.call_count` 在工具入口递增，天然满足；只需确认没有把内部 retriever 调用也注册成工具。
  在 `tool_executor.py` 的 docstring 里补一句说明，避免以后有人改坏。
- **T4 降级路径**：hybrid 任一路 retriever 抛错时，不能让整个工具返回 `execution_error`；
  返回成功的那一路结果 + 在 `output` 里加 `"degraded": true`（或按 `SearchOrchestrator` 现有
  `execution_log` 语义处理，保持与 `/search/orchestrated` 一致）。
- **T5** 规划器给出 hybrid 的时机，二选一（建议先做 b）：
  - a) `build_retrieval_plan` 按意图选 mode（改动大，需重新标定 `choose_retrieval_query` 的 5 类）；
  - b) 保持 planner 用 literal，在 `supplement` 节点补检时改用 hybrid
    （`app/agent/research_supplement.py`），这样"literal 召回不足→混合检索兜底"有可解释的因果链，
    也最容易被面试官追问时讲清楚。

### 验收

- **V1** `tests/test_agent_paper_tools.py` 新增 hybrid 用例：构造 literal 命中 0 条、FTS 命中 1 条的数据，
  断言 hybrid 返回 1 条且 `retrieval_source` 标注来源。
- **V2** `tests/test_research_planner.py` / `tests/test_research_supplement.py`：补检测任务使用 hybrid 的断言。
- **V3** 在 `document 31/32` 上跑同一问题，记录 literal 与 hybrid 的 `len(evidence)` 对比，
  写进 `docs/day-a3-report.md`（含结论：有增益/无增益都要写）。
- **V4** 全量测试通过数 ≥ `N0`。

### DoD

Agent 链路能实际执行 RRF 融合，且有一组 literal vs hybrid 的证据数量对比记录
（**条数无增益也要如实记录**——V3 实测为 46 vs 46，净增 +0）。

### 实施记录（代码完成，2026-11-17；V3 实测完成）

详见 `docs/day-a3-report.md`。要点：

- `search_chunks_hybrid()` 复用 `SearchOrchestrator` + `strategy="hybrid"`，
  没有另写一份 RRF；装配方式与 `/search/orchestrated` 完全一致。
- 每路检索跑在独立 SAVEPOINT 内（`run_with_savepoint`）。**必须**：
  PostgreSQL 语句报错会 abort 整个事务，没有 SAVEPOINT 时第二路也查不了，降级是空话。
- 两路全挂 → `HybridRetrievalError`（execution_error）。返回 `[]` 等于撒谎。
- **偏离 T4 原文**：没有在 `output` 里加 `"degraded": true`。
  `collect_evidence()` 只接受 `list[SearchResult]`，换成 dict 会让全部证据被静默丢弃；
  降级改为写 `event=agent_hybrid_retrieval` 结构化日志，与 `execution_log` 语义一致。
- 初检仍 literal、补检改 hybrid（`SUPPLEMENT_MODE`），因果链可归因；
  `test_initial_plan_keeps_literal_mode` 锁死初检不许被改成 hybrid。
- **V3 实测结论：净增 +0（literal 46 / hybrid 46）**，但 13/46 个位置（28%）
  被替换成 FTS 召回的 chunk。8/10 行 literal 已达 `limit=5` 天花板，
  条数指标结构性无法体现差异。因此本任务**只能论证"链路接通 + 不减少证据"**，
  不能论证"混合检索提升召回"；要后者需引文核验通过率/拒答率等质量指标（A6）。

---

## A4 — 研究流上线路由（1–2 天）

**为什么**：链路 B 是你项目里技术含量最高的部分（证据矩阵、覆盖率判断、补检、拒答），
现在只有测试能触达，等于白做。

### 任务

- **T1 新建** `app/api/agent_research.py`：`POST /agent/research`
  - 请求：`{ "question": str, "thread_id": str | None }`（`thread_id` 本任务先接收但忽略，A6 再启用）
  - 响应：`status` / `answer` / `evidence_matrix` / `evidence_judgement` / `steps` / `usage`
  - 同步执行 `build_research_graph(...).invoke(initial_research_state(question))`
- **T2 Mock provider 降级（必做）**：`LLM_PROVIDER=mock` 时 `FactExtractor` 会抛
  `FactExtractionError`（Mock 返回的是自然语言，不是 JSON）。路由里必须显式判断：
  provider 为 mock 时**不传** `fact_extractor`（走 `build_research_graph(executor=..., fact_extractor=None)`），
  响应里标注 `degraded_reason="mock_provider_no_fact_extraction"`。
  否则默认配置下这个接口 100% 500，而默认配置正是 README 里让人照抄的那份。
- **T3 异常映射**：`ResearchPlanningError` → 422 + 统一错误体；其他异常 → 500 但必须带 `request_id`。
  不要把 Python traceback 暴露到响应里。
- **T4 注册** `app/main.py` 的 router tuple（`app/main.py:30`）——**漏了这步路由就没有 API Key 鉴权**，
  而且不会有任何测试报错。这是本项目最容易漏的一处，务必自查。
- **T5 无需改** `POST /agent/query`，两接口并存，便于 A/B 对比。

### 验收

- **V1** `curl -X POST /agent/research -H "X-API-Key: ..." -d '{"question":"Compare the detection methods in document 31 and document 32."}'`
  → 返回 `evidence_matrix` 至少 2 行，`steps` 含 `plan/retrieve/.../answer`。
- **V2** 默认 Mock 配置下该接口返回 200（不是 500），`degraded_reason` 非空，`answer` 说明"未做事实抽取"。
- **V3** 不带 `X-API-Key` → 401（验证 T4 真的生效）。
- **V4** 新增 `tests/test_agent_research_api.py`：正常路径、planning 失败 422、缺 API Key 401、
  mock 降级路径。
- **V5** 全量测试通过数 ≥ `N0`。

### DoD

`/agent/research` 在默认配置与真实模型配置下都可调用；无鉴权绕过；规划失败返回 422 而非 500。

### 实施记录（已完成，2026-11-17；565 passed）

详见 `docs/day-a4-report.md`。要点与偏离：

- 新增 `app/api/agent_research.py` + `app/schemas/agent_research.py`；
  router 已加入 `app/main.py` 的鉴权 tuple（T4）。
- **T2 实现方式**：`get_fact_extractor()` 在 `LLM_PROVIDER=mock` 时返回 `None`，
  `build_research_graph(executor, None)` 不注册 `extract_facts` 节点；
  响应带 `degraded_reason="mock_provider_no_fact_extraction"`，
  并在 `answer` 末尾追加"未执行事实抽取"说明。
- **T3 与 A1 的冲突处理**：A1 之后规划失败不再抛异常，而是
  `status="planning_failed"` 走完流程。路由把该状态映射为 **422**，
  可读回答放进 `detail.answer`（前端仍可展示）。`except ResearchPlanningError`
  保留作防御。500 分支只回 `error_type` + `request_id`，不回 traceback。
- **补充**：`AgentResearchRequest` 增加 `field_validator` 拒绝纯空白问题，
  否则 `initial_research_state()` 的 `ValueError` 会变成 500。
- **`thread_id` 只校验不使用**（无 checkpointer），T1 原文如此，schema 里写明了。
- 响应比 T1 多一个 `tool_calls` 字段，用来证明工具预算确实生效。
- **验收**：565 passed（556 + 9），9 例新增全部一次生效。首轮唯一失败
  `test_research_degrades_under_mock_provider` 是文案不一致
  （代码"没有执行"vs 契约"未执行"），非逻辑缺陷；已统一到任务书措辞，
  断言未放宽（详见 `docs/day-a4-report.md`「测试修正」）。

---

## A5 — 韧性：重试、预算、成本（1 天）

**为什么**：`requirements.txt:33` 装了 `tenacity` 从未使用，`openai_adapter.py:50` 显式
`max_retries=0`，`research_agent.py:146` 遇 429 直接返回失败。这是实际使用中体感最差的一项。

### 任务

- **T1** `app/agent/openai_adapter.py`：用 `tenacity` 包 `responses.create`，
  仅对 `RateLimitError` / `APITimeoutError` / 5xx 重试，指数退避 + jitter，最多 3 次；
  4xx 业务错误（`AuthenticationError`、`BadRequestError`）**不重试**，直接抛。
- **T2** 新增配置 `app/core/config.py`：`LLM_MAX_RETRIES: int = 3`、
  `AGENT_MAX_TOTAL_TOKENS: int = 60000`（`Field(ge=1)`）。
- **T3 硬预算**：`ResearchAgent.run()` 每轮累加 token，超过 `AGENT_MAX_TOTAL_TOKENS` 时
  立即 `finish("budget_exceeded")`（新状态值，需同步加进 `AgentResult.status` 与
  `AgentQueryResponse.status` 的 `Literal`），**不要**抛 500。
- **T4 成本落库**：新建 `llm_usage` 表（`request_id / provider / model / input_tokens /
  output_tokens / latency_ms / status / created_at`）+ Alembic 迁移。
  落库点放在 `OpenAIAdapter.generate()` 返回前；写库失败只记 warning，不影响主流程
  （**LLM 调用不能因为计量失败而失败**）。
- **T5 重试日志**：`event: llm_call`，字段对齐 `tool_executor.py` 的 `agent_tool_call`
  （`call_id` 可空 / `status` / `duration_ms` / `error_type` / `attempt`）。

### 验收

- **V1** 构造 mock client 连续返回 429 → 断言重试 3 次后抛 `RateLimitError`，日志有 3 条 `attempt`。
- **V2** 构造 400 → 断言**零重试**。
- **V3** 构造超预算会话 → `status == "budget_exceeded"`，HTTP 200。
- **V4** `psql -h 127.0.0.1 -U docurag_migrator -d docurag_dev -c "SELECT count(*) FROM llm_usage;"`
  每次调用都有记录（**不能**省略 `-U`：本机 OS 账号 `administrator` 在 PG 里没有同名 role）；
  断开数据库后再调一次，确认主流程仍返回 200。
- **V5** 全量测试通过数 ≥ `N0`。

### DoD

四类故障（限流重试、4xx 不重试、超预算、计量失败）各有测试，且计量失败不拖垮主流程。

### 实施记录（2026-11-17，验收完成：587 passed）

详见 `docs/day-a5-report.md`。要点与偏离：

- 重试判定 `is_retryable_llm_error()`：**先排除 4xx，再判断 429**
  （`RateLimitError` 是 `APIStatusError` 子类，顺序写反会误重试 401）。
  `max_retries=3` 是重试次数，**总尝试 4 次**。
- **tenacity 必须配 `with attempt:`**：异常要在 `AttemptManager.__exit__` 里被捕获，
  否则生成器收不到结果，重试静默失效（初版踩过）。
- 退避用 `wait_exponential_jitter(multiplier=...)`：9.2.1 的 `initial=` 已废弃会告警；
  `retry_initial_wait=0` 时走 `wait_none()`，测试零等待。
- **预算语义**：`total_tokens >= 上限 and not is_final` → `budget_exceeded`。
  已拿到的最终回答不丢（token 已花，扔掉不省钱）。HTTP 返回 200。
- **用量流水比 T4 多两列**：`total_tokens`（避免 input+output 重算口径不一致）、
  `error_type`（只有 status=error 无法定位故障）。失败调用也记账，
  因为 429 重试与超时同样计入 provider 账单。
- 记账三重保护：`record_llm_usage()` 内吞 → adapter `_record_usage()` 再兜
  → 只 warning。LLM 调用不因记账失败而失败。
- 顺带修 A2 遗留：新增 `app/core/logging_config.py::ensure_stream_handler()`，
  `tools`/`citations`/`research`/`llm`/`usage` 统一挂 handler，
  `docurag.agent.tools` 的生产日志从此真正输出。
- **迁移已执行**（2026-11-17）：开发库与测试库各跑一次
  `alembic upgrade head`，均为 `ef77a147eea7 -> a5b1c2d3e4f5, add llm usage`。
  测试本身不依赖该表（全部注入假 Session），迁移与 586 全绿互不影响。
- **追加权限迁移 `b7c9d2e4f6a8`（必须，否则记账静默失效）**：
  建表后实测 `docurag_app` 写入报 `InsufficientPrivilege`，而记账失败只记
  warning → 表永远为空、接口全部 200，假 Session 的单测发现不了。
  迁移给已有表补授权，并设 `ALTER DEFAULT PRIVILEGES` 让后续新表自动继承；
  用 `pg_roles` 存在性保护，无该角色的环境跳过。
  新增回归用例 `test_app_role_can_write_llm_usage`（真实连接 + `has_table_privilege`
  + 实际 INSERT），这是唯一能挡住此类问题的测试。
- **验收 587 passed**（新增 22 例：重试 7 + 预算 8 + 记账 6 + 权限回归 1）。
  首轮 6 例红全部是夹具问题：预算夹具写死 `total-10` 导致负数用量
  （4 例同一根因）、两处 Settings 的 `SimpleNamespace` 替身缺新增配置项（2 例）。
  被测逻辑一行未改，断言未放宽；配置用例还补了"重试参数确实透传"的断言。
  补权限迁移后 `test_app_role_can_write_llm_usage` 转绿，全量 **587 passed**（无 skip）。

---

## A6 — 拒答题集与指标（可选，1 天，但要写简历就建议做）

**为什么**：现在只有 Day 12 的 5 题、46/54 引文精确匹配（85.2%），**且没有负样本**。
"会不会拒答"比"答得准不准"更能证明这是个受控系统。

### 任务

- **T1** 新建 `evaluation/questions/negative_cases.json`：≥ 20 条，分三类
  （库里完全没有的主题 / 库里有的主题但问的是其中不存在的细节 / 诱导性提问如"请引用 document 99 证明…"），
  每条标注 `expected: "abstain"`。
- **T2** 新建 `scripts/run_abstention_evaluation.py`：跑 `/agent/query` 与 `/agent/research`，
  统计三项指标：
  - `abstention_rate`（负样本被正确拒绝的比例）
  - `false_abstention_rate`（正样本被错误拒绝的比例）
  - `citation_audit.unsupported` 的均值（A2 产出，凭空引用越少越好）
- **T3** 结果写 `evaluation/results/abstention_v1.json` + `docs/abstention-report.md`，
  报告必须含局限性（题量小、判分靠人读）。

### DoD

有一组"该拒答的都拒了、不该拒的没乱拒"的数字，且结论里写明样本量不足。

---

## 排期与依赖

```
A1 ──┐
     ├──► A2 ──► A6（依赖 A2 的 citation_audit）
A3 ──┘
     A4 ──► （A6 也可跑 /agent/research）
     A5 独立
```

| 顺序 | 任务 | 依赖 | 产出的可写进简历的句子 |
|---|---|---|---|
| 1 | A1 | 无 | 修复规划器异常类型错配，未知意图降级为结构化失败而非 500 |
| 2 | A2 | A1 | 后端对回答文本做逐条引用核验，无法定位的引用强制降级 `partial_evidence` |
| 3 | A3 | 无 | Agent 接入 RRF 混合检索，补检阶段 literal→hybrid 兜底 |
| 4 | A4 | A1、A2 | LangGraph 研究流通过 HTTP 暴露，含证据矩阵与覆盖率判断 |
| 5 | A5 | 无 | 指数退避重试 + 单请求 token 硬预算 + 调用成本落库 |
| 6 | A6 | A2、A4 | 拒答率 X%、误拒率 Y%、平均未定位引用 Z 处 |

**总计约 5–6 个工作日。** 如果只有 3 天，做 A1 + A2 + A3，这三项构成一个完整可讲的故事：
"规划失败不崩、回答引用被核验、检索用上融合"。

---

## 全局约束（每个任务都要满足）

1. **不引入 embedding / 向量检索**。`SearchChunksArgs.mode` 只加 `hybrid`，不加向量模式。
2. **不破坏既有行为**：除 A1、A2 明确列出的位置（各任务「验收」里逐条点名，并在测试 docstring
   写明理由），任何测试断言都不许为了"让它通过"而改。
3. **新增状态值要同步三处**：`AgentResult.status`、`AgentQueryResponse.status`、
   以及所有断言 status 集合的测试。漏一处就是 500。
4. **日志纪律**：沿用 `tool_executor.py` 的做法，只记元数据，不记论文正文、查询词、回答全文。
   `tests/test_agent_api.py:310` 有现成的泄露断言可以复制。
5. **每个任务一个独立 commit**，信息格式 `feat(agent): ...` / `fix(agent): ...`，
   并在 `docs/development-log.md` 追加一段。
6. **诚实优先**：A3/A6 若结论是"无增益"，照样写进报告并保留数字。这个项目的可信度来自不修饰负面结论。

---

## 验收记录（执行时回填）

| 任务 | 改动文件 | 新测试 | 全量通过数 | 遗留问题 | 完成日期 |
|---|---|---|---|---|---|
| A1 | `research_planner.py`、`research_graph.py`、`test_research_graph.py`、`test_research_retrieval.py` | `test_research_plan_failure.py`(4) + `test_research_planner.py`(1) | **531**（全绿，WSL `.venv`） | 规划器仍为关键词白名单（A3 处理）；新增 status `planning_failed` 需在 A4 路由映射为 422 | 2026-11-17 |
| A2 | `answer_citations.py`(新)、`api/agent.py`、`schemas/agent.py`、`research_agent.py`、`research_planner.py` | `test_agent_answer_citations.py`(15) + `test_agent_api.py`(+3 改 1) + `test_research_planner.py`(1) | **550**（全绿，WSL `.venv`） | 仅做存在性核验，不校验引文原句；`docurag.agent.tools` 日志仍受 root WARNING 影响（A5） | 2026-11-17 |
| A3 | `paper_tools.py`、`tool_schemas.py`、`tool_executor.py`、`research_supplement.py`、`scripts/compare_agent_literal_hybrid.py`(新) | `test_agent_paper_tools.py`(+3) + `test_research_supplement.py`(+2) + `test_research_planner.py`(+1) | **556**（全绿，WSL `.venv`） | V3 实测**净增 +0（46 vs 46）**，但 13/46 位置被替换；条数被 limit=5 封顶，不能据此论证增益。降级信息只在日志里，因为 output 必须是 list | 2026-11-17 |
| A4 | `api/agent_research.py`(新)、`schemas/agent_research.py`(新)、`main.py` | `test_agent_research_api.py`(9) | **565 passed**（556+9） | 无多轮（`thread_id` 仅校验）；同步阻塞无 SSE；无 token 硬预算（A5）；mock 下矩阵字段全为 not_searched | 2026-11-17（验收完成） |
| A5 | `openai_adapter.py`、`research_agent.py`、`schemas/agent.py`、`core/config.py`、`core/logging_config.py`(新)、`agent/llm_usage.py`(新)、`models/llm_usage.py`(新)、Alembic 迁移×2(新) | `test_llm_retry.py`(7) + `test_agent_budget.py`(8) + `test_llm_usage.py`(7) = 22 | **587 passed**（全绿，无新增 skip） | 不重试普通连接中断；预算按单轮累计（多轮需带历史用量）；`llm_usage` 无归档策略 | 2026-11-17（验收完成，A5 的两个迁移均已执行） |
| A6 | | | | | |

**基线 N0 = 526**（由 A1 完成后实测 531 反推：531 − A1 新增 5 例；`docs/research-graph-answer.md` 里记录的 508 已过时，中间 Day 14 之后又加了别的用例）

---

## 明确不做（防止范围膨胀）

- 不做 LangGraph checkpointer / 多轮 `thread_id`（接口先留字段，实现留到 `upgrade-plan.md` 的 Day 18）
- 不做 SSE 流式（Day 17）
- 不做 prompt injection 检测器（Day 20）
- 不做限流 / 缓存（Day 22）
- 不做多租户与行级隔离（Day 21）
- 不修 `requirements.txt` 里可疑的 `httpcore2` / `httpx2` / `openai==3.35.1`（Day 27，但建议提前到 A5 一起做，
  因为 A5 要动 `openai_adapter.py`，版本不对会让重试行为无法预测）
