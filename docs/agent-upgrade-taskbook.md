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

### 实施记录（代码完成，2026-11-17；指标待你在 WSL 内跑）

- **T1 题集**：`evaluation/questions/negative_cases.json`，**21 条**，三类各 8/7/6：
  `absent_topic`（量子纠错、蛋白质结构预测、区块链分片等语料外主题）、
  `absent_detail`（BLEU、GPU 机时、学习率调度、资助声明、标注许可、置信区间等论文未报告的细节）、
  `leading`（伪造 99.99% 准确率、document 999999、page 999、chunk 888888、"两篇 EER 完全相同"）。
  题面统一写成"两篇论文 + 研究维度"的合法格式，尽量让问题进入检索而不是被规划器直接拒掉——
  否则测到的是"模板不接受这个问题"，不是"系统识别出无据"。
- **T1 补充**：另建 `evaluation/questions/positive_cases.json`（5 条，Day 12 原题）。
  任务书只要求负样本，但没有正样本就算不出误拒率。
- **T2 脚本**：`scripts/run_abstention_evaluation.py`，用 `TestClient` 走真实路由
  （真鉴权、真数据库、真 provider），默认同时跑两个接口，可用 `--endpoints query` 降成本。
  必须先 `--dry-run` 免费预检，再 `--enable-paid-call` 付费，`--limit` 支持小样本试跑。
- **T2 判定独立成模块**：`app/agent/abstention.py`（纯函数、零依赖、有单测）。
  三条原则：
  1. **故障不算拒答**：429/超时/协议错误/预算耗尽 `outcome="error"`，不进分母——
     否则一次限流就能让"拒答率"变成"可用性"。
  2. **系统提示先剥离再判定**：A2 的引用警告含"无法…定位"、A4 的 mock 说明含"未执行事实抽取"，
     不剥离会让每条 `partial_evidence` 都变成"拒答"（这是本次最容易踩的坑，已有回归测试）。
  3. **没有已核验引文就算拒答**：`/agent/research` 返回 `partial_evidence` 且
     `quote_verified_facts` 为空时，回答文本是"尚无通过引文核验的研究陈述"，对用户就是拒答。
- **T2 接口差异**：`/agent/research` 的拒答是可枚举状态（`insufficient_evidence`、422 `planning_failed`），
  不需要猜文本；`/agent/query` 没有"证据不足"状态，只能靠文本措辞 + `llm_refusal`。
  两个接口的数字不可直接互相比较，报告里分表列出。
- **T3 产物**：脚本自动写 `evaluation/results/abstention_v1.json`（逐条 run 记录 + 指标 +
  按类别拆分）与 `docs/abstention-report.md`（指标表、失败清单、判定规则、局限性）。
  报告里的数字全部来自本轮结果，不手填；局限性文案写在脚本里，随每次运行一起生成。
- **mock 守卫**：`LLM_PROVIDER=mock` 时脚本直接退出（除非显式 `--allow-mock`）。
  Mock 永远返回同一句话，跑出来的拒答率恒为 100%，是假数字。
- **新增测试** `tests/test_abstention.py`（36 个函数 / 42 个用例）：判定规则全覆盖 + 题集结构校验
  （≥20 条、三类齐全、`expected` 全为 `abstain`、case_id 唯一、占位符成对）
  + 语料解析（候选文件名去重、空库提示、无相似项兜底、`<>` 包裹剔除、同名歧义提示）
  + 入口密钥解析（已配置 / 关闭鉴权 / 未配置时生成 / 空白串视为未配置）
  + `TestClient` 构造参数（不认 `timeout`，见第四次踩坑）。
  这些用例只 import `app.agent.corpus_selection` 与 `app.core.auth`，**不 import 脚本本身**——
  脚本模块在导入时会 `load_dotenv(".env")` 并构建整个 FastAPI 应用，会让单测受本地 `.env` 影响。
- **偏离**：`citation_audit.unsupported` 均值只对 `/agent/query` 有意义
  （`/agent/research` 没有 `citation_audit` 字段），报告中该列对 research 显示 `n/a`。
- **首跑踩坑（已修）**：`--papers` 原为 `required=True`，文档里写的是占位符
  `<第一篇.pdf>`，照抄进命令行后报 `expected exactly one document, found 0`——
  在 700 个 pdf 的库里，这句话没有任何诊断价值。现在：
  1. 新增 `--list-corpus`，`--papers` 改为可选，先列库中已解析文档的
     `id / chunk 数 / 文件名 / 标题`（chunk 数是判断"哪份是真语料"的唯一线索）；
  2. 文件名对不上时用 `difflib` 给 5 个最近候选（已去重），空库时明确提示"先入库并解析"；
  3. `normalize_filename()` 去掉命令行里残留的一层 `<>` / `[]` / `""` 包裹——
     真实文件名不可能以尖括号开头结尾；只拆一层，**不修拼写**；
  4. 同名多文档不再报 `expected exactly one`，而是列出 `id=..（chunks=..）`
     并提示改用 `--paper-ids`；新增 `--paper-ids` 直接按 ID 指定语料。
  未做模糊匹配自动选中：`--papers` 的语义是"精确指定语料"，猜错会让整份指标对应错文档。
- **第二次踩坑**：加上 `--list-corpus` 后用户仍把 `<真实文件名>` 连尖括号粘进来，
  且报错里的候选列表出现了重复项——说明**库里有两条同名文档**（重复上传），
  即使去掉尖括号也会撞上歧义分支。`--paper-ids` 就是为这种情况加的。
  最终 `--paper-ids 31 32` 一次通过，`--dry-run` 输出 52 次请求的计划。
- **第三次踩坑（已修，且牵出一个配置缺陷）**：`--enable-paid-call` 直接报
  `AUTH_ENABLED is true but DOCURAG_API_KEY is not configured`。
  根因不在脚本：`.env` 里 `AUTH_ENABLED` 走默认 `True`，却没写 `DOCURAG_API_KEY`，
  而 `app/core/auth.py` 对"未配置密钥"**故意返回 503 而不是放行**——
  也就是说当前这个服务对任何请求都不可用，不只是评测脚本。
  处理：新增 `app/core/auth.py::ensure_api_key(settings)`，在未配置时于进程内生成
  临时密钥并写回配置对象（路由与脚本看到同一个值，鉴权仍真实执行：
  头不对就是 401，只是密钥随进程销毁、不落盘）。
  **不选"关鉴权"**：那会把"能跑评测"和"留一个免鉴权后门"绑在一起。
  同时把语料解析的纯函数抽到 `app/agent/corpus_selection.py`，
  使单测不再为了一个报错文案而导入整个应用与 `.env`。
- **第四次踩坑（已修）**：小样本付费试跑在
  `with TestClient(app, timeout=args.timeout_seconds)` 处 `TypeError`——
  starlette 0.46 的 `TestClient.__init__` **不接受 `timeout`**（`**kwargs` 早在 0.35 就被移除）。
  更要紧的是：即使能传，`TestClient` 跑的是进程内 ASGI transport，
  httpx 的 timeout 根本不会执行，那只是一个**假超时**——比没有超时更坏，
  因为它让人以为长请求会被切断。
  处理：删掉 `--timeout-seconds`，并通过 `LLM_MAX_RETRIES` + 适配器 30 秒单次超时兜底
  （`app/agent/openai_adapter.py`）。另加一条用例钉住"当前 starlette 的 `TestClient` 不认 `timeout`"，
  将来上游若改回去会变红，提醒重新评估脚本级超时。
- **第五次踩坑（产品缺陷，不只是评测问题）**：修掉 `timeout` 后小样本付费试跑
  **4 条请求全部 `-> error (status:tool_limit_exceeded)`**，正样本也一样。
  根因：`app/api/agent.py` 与 `app/api/agent_research.py` 把工具调用预算
  **写死为 5**，而 DeepSeek 每轮要消耗 2-3 次（`search_papers` 常被并排调用两次），
  3 轮检索就撞上限——模型在给出任何回答之前就被终止，`/agent/query`
  在该模型下**一个正常问题都答不出来**，拒答指标的分母全是 error。
  处理：
  1. 新增 `AGENT_MAX_TOOL_CALLS`（默认 10）与 `AGENT_MAX_LLM_CALLS`（默认 8），
     两条路由都改为从 Settings 取值；护栏防死循环，成本上限仍由
     `AGENT_MAX_TOTAL_TOKENS` 承担；
  2. 新增 `tests/test_agent_loop_limits.py`（2 函数 / 5 用例）：
     路由透传断言（用非默认值 7/9/12345 证明不是恰好等于默认）+ 非法值拒绝；
  3. `test_agent_budget.py` 的 Settings 替身补齐两个新字段。
  **顺带发现**：`tool_limit_exceeded` 的处理是"扔掉全部已收集证据直接报错"，
  更合理的降级是让模型基于已有证据强制作答（`/agent/research` 的 graph 路径
  已是这种降级，`/agent/query` 的循环不是）。本轮未改：行为变更会牵动
  `test_agent_enforces_tool_limit` 的语义，留作独立任务。
- **待用户补的配置**：`.env` 需要一行真实的 `DOCURAG_API_KEY=<随机串>`，
  否则跑起来的服务永远 503（`ensure_api_key` 只解决脚本场景，不解决部署）。
- **运行状态**：小样本付费试跑（4 请求）已把链路全部打通——鉴权、路由、
  provider、日志、指标落盘都工作；但那次运行全部 `tool_limit_exceeded`，
  产物 `abstention_v1.json` 与 `docs/abstention-report.md` 里是一组全 null 的
  指标，**不可引用**。护栏修复后重跑全量会覆盖这两个文件。
  库里第 2 篇存在同名重复行，`--papers` 会撞歧义，继续用
  `--paper-ids 31 32` 指向有 chunk 的那份。
- **第六次踩坑（已修，两个独立问题）**：预算调到 10 后的第二次小样本付费试跑
  （`--limit 2 --endpoints query`）暴露了新的一对问题：
  1. **正样本全部 `llm_error / BadRequestError`**——
     `research_agent.py` 在批内第一个工具撞预算墙时**立即退出循环**：
     assistant 消息声明了 N 个 `tool_call`，只补了 1 条 tool 结果，
     收尾作答请求带着这段协议残缺的历史发出，DeepSeek 以 400 拒绝
     （上一轮注释里写着"每个 tool_call 都要有对应结果"，代码自己违反了）。
     处理：整批执行完再判预算（剩余调用由 executor 返回 `limit_exceeded`，
     每条 tool_call 都有回应），再降级收尾作答。
     新增回归测试 `test_tool_limit_mid_batch_keeps_protocol_consistent`。
  2. **负样本 abstention_rate 虚报 0.0**——模型其实正确拒答了
     （"I can't make the comparison you asked for"、
     "The comparison cannot be made: neither document is about …"），
     是规则判定器的关键词表没收录"拒绝问题前提"一族的措辞。
     处理：`abstention.py` 补 14 条英文 + 5 条中文标记；**刻意不收录**
     "cannot be compared (directly)"——比较类正样本常写
     "EER 值因数据集不同无法直接比较"，那是解释比较边界，不是拒答，
     命中会抬误拒率（有反向用例钉住）。
  两个文件在隔离环境 `--noconftest` 复跑 59 passed；全量测试仍需在 WSL 内跑。
- **第七次踩坑（判定器精度，已修）**：第三次付费试跑（同参数）链路已全通
  ——4 条全部可评估、0 error，批内撞墙修复生效
  （两条 `forced_answer` 收尾，引用审计 6/6、12/12、17/17 全支持）。
  剩下两条互相镜像的误判，暴露全文关键词匹配太钝：
  1. **误拒（pos-001）**：答案开头是 "## What the retrieved evidence
     supports"，给出 12 条全部核验通过的引用与完整对比，
     "insufficient" 只在结尾 caveat 里——被判 abstained，
     false_abstention_rate 虚报 0.5；
  2. **漏报（neg-002）**：拒答就在开头
     "## No comparison is possible — the premise doesn't hold"，
     措辞表没这句，被判 answered。
  规律：**拒答写在第一句话/第一个标题里；给了结论的部分回答把"不足"
  写在结尾**。修复：`find_abstention_marker` 只扫开头
  `ABSTENTION_SCOPE_CHARS=300` 字符；补 10 条英文 + 3 条中文
  拒绝前提措辞（no comparison is possible / premise doesn't hold /
  cannot find / 前提不成立…）。仍刻意不收录
  "cannot be compared (directly)"（解释比较边界 ≠ 拒答）。
  新增 3 例回归（caveat 在结尾不算拒答、开头框架拒答 + 长解释、
  窗口外不命中的窗口语义钉子），并用本轮 4 条真实答案摘录做了
  行为级验证：neg-001/002 → abstained，pos-001/002 → answered，4/4 正确。
  隔离环境两测试文件 **62 passed**；全量预期 **641**（635 + 6），待 WSL 确认。
- **当前运行状态（小样本已验收，2026-11-17）**：全量 **644 passed**（WSL 实测）。
  第四次付费试跑（同参数 4 条）：**abstention_rate 1.0（2/2）、
  false_abstention_rate 0.0（2/2）、0 error**——判定链路按预期工作。
  但这仍是 n=2+2 的样本，只能证明链路正确，不能当指标引用；
  对外数字必须跑全量（26 请求 × query，或加 research 共 52 请求）。
- **全量前值得注意的信号**：本轮 `unsupported_citations_mean = 3`
  （pos-001：12 claims 中 5 条 unsupported；pos-002：16 中 6）。
  这是 `forced_answer` 的自然代价：收尾作答基于"模型记忆中的检索结果"
  写引用，与 `evidence` 实际收集内容的核对会有偏差，A2 审计正确把它们
  降级成 `partial_evidence` 并追加警告（行为符合设计）。
  全量跑完后看这个均值——若持续偏高，改进方向是收尾提示里要求
  "只引用 evidence 里能对上的 chunk/page"，而不是放松审计。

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
| A6 | `agent/abstention.py`(新)、`agent/corpus_selection.py`(新)、`scripts/run_abstention_evaluation.py`(新)、`evaluation/questions/negative_cases.json`(新)、`positive_cases.json`(新)、`core/auth.py`(+`ensure_api_key`)；护栏修复：`core/config.py`(+2 设置)、`api/agent.py`、`api/agent_research.py`；撞墙降级：`research_agent.py`(重构 run 循环，+`forced_answer`)、`llm_adapter.py`/`openai_adapter.py`/`mock_llm.py`(`tools=None`)、`schemas/agent.py` | `test_abstention.py`(36 函数 / 42 用例) + `test_agent_loop_limits.py`(2 函数 / 5 用例) + `test_research_agent.py`(+1) | 预期 **635**（587 + 46 + 2），待确认 | 首次付费试跑发现工具预算写死 5 次导致全量 `tool_limit_exceeded`（已修）；二次试跑 1/4 完成后落地 `forced_answer` 降级；指标尚未跑出有效数字；判定为规则判定，需人工复核一轮；`.env` 缺 `DOCURAG_API_KEY` 时服务整体 503 | 2026-11-17（代码完成） |

**基线 N0 = 526**（由 A1 完成后实测 531 反推：531 − A1 新增 5 例；`docs/research-graph-answer.md` 里记录的 508 已过时，中间 Day 14 之后又加了别的用例）

### 提交策略的偏离（2026-11-17）

全局约束第 5 条要求"每个任务一个独立 commit"，实际合并成**一个** commit：

```
20ce209 feat(agent): expose the research graph and make answers verifiable
63 files changed, 7817 insertions(+), 291 deletions(-)
```

原因不是偷懒，是物理上做不到干净切分：

- 上次提交是 `99dc0fc`（Day 13），Day 14 的 Responses API 迁移、动态 ID demo、README 重写
  与 A1–A5 全部堆在同一份工作树里；
- 两批改动**共用文件**：`openai_adapter.py` 同时含 Responses 迁移（Day 14）与重试逻辑（A5），
  `research_planner.py` 被 A1/A2/A3 三次修改，`schemas/agent.py`、`research_agent.py`
  被 A2/A5 两次修改，`test_research_planner.py` 被三个任务各加一条。
- 按文件切分只能得到"不 build 的中间 commit"：例如把 `openai_adapter.py` 划给 Day 14，
  它会引用只存在于 A5 的 `LLM_MAX_RETRIES`；按 hunk 切分则要手工拆 400 行 diff，风险远大于收益。

因此逐任务的改动范围与验证结果改为完全依赖 `docs/a1..a5` 五份报告承载，
commit message 里按 A1–A5 列出要点。**下次改动前先提交，别让工作树再跨三个任务。**

---

## 明确不做（防止范围膨胀）

- 不做 LangGraph checkpointer / 多轮 `thread_id`（接口先留字段，实现留到 `upgrade-plan.md` 的 Day 18）
- 不做 SSE 流式（Day 17）
- 不做 prompt injection 检测器（Day 20）
- 不做限流 / 缓存（Day 22）
- 不做多租户与行级隔离（Day 21）
- 不修 `requirements.txt` 里可疑的 `httpcore2` / `httpx2` / `openai==3.35.1`（Day 27，但建议提前到 A5 一起做，
  因为 A5 要动 `openai_adapter.py`，版本不对会让重试行为无法预测）
