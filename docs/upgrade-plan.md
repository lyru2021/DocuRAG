# DocuRAG 每日任务与验收清单（Day 14 – Day 27）

目标岗位：后端开发 / Agent 开发 · 约束：**不引入 embedding / 向量检索** · 起始：2026-10-27

每天三段：**任务（T）** → **验收（V）** → **完成标准（DoD）**。
所有命令在项目根目录、`.venv` 已激活的前提下执行。

---

## 前置更正（务必先读）

1. **检索指标基础设施已经存在**，不是待建。`app/evaluation/metrics.py`、`postgres_retriever.py`、
   `postgres_fusion.py`、`snapshot_builder.py` 齐备，Day 10 已跑出结果。上一版计划里
   「建标注集和指标」是误判。
2. **不做 embedding 是正确决策**。15 道评测题全是术语型 query，literal 已达
   Recall@5 = 1.0 **饱和**，向量检索在这套题上无增益空间。
3. **三个脚本有硬编码，会在 Day 15/16 挡住你**，已在对应日期的任务里写明如何绕过：
   - `scripts/run_postgres_search_evaluation.py`：`QUESTIONS_PATH` 写死、
     `verify_inputs()` 断言 `document_ids == {31, 32}`、强制 `docurag_dev`、
     **结果文件已存在则 `SKIP` 不覆盖**。
   - `scripts/build_day10_report.py`：输出文件存在则抛 `FileExistsError`。
   - `scripts/build_search_snapshots.py`：快照存在则抛 `FileExistsError`。

---

# Day 14 — 文档整合与指标上墙 ✅ 已完成（10-27）

- `docs/upgrade-plan.md` 建立；`README.md` 改为指针文件；
- `README_DocuRAG.md` 新增 `## Retrieval quality evaluation`（Day 10 消融表 + 指标定义 + 饱和局限）；
- `README.md` 原本声称 embedding/pgvector「尚未实现」，与 Day 13 真实状态冲突，已消除。

**回归验收**：打开 `README_DocuRAG.md` 能直接看到 Recall@5 / Hit@5 / MRR@5 表格；`README.md` 不含任何与现状矛盾的"planned"描述。

---

# Day 15 — FTS 词干化：simple → english（10-28，约 4h）

**为什么**：索引 `e43972c76294` 用 `to_tsvector('simple')`，不做词干化，
"models" 匹配不到 "model"。这是 FTS 的 MRR@5（0.6722）被 literal（0.9667）碾压的主因。
这是整个路线图里**投入产出比最高**的一天，且是简历上唯一能写「优化前 X → 优化后 Y」的地方。

### 任务

- **T1. 归档现有实验结果**（不归档会被脚本 SKIP，看不到新数据）
  ```
  mkdir -p evaluation/results/archive_day10
  mv evaluation/results/chunk300_overlap50_*_postgres.json evaluation/results/archive_day10/
  mv evaluation/results/chunk500_overlap50_*_postgres.json evaluation/results/archive_day10/
  ```
  保留 `archive_day10/` 里的 JSON 作为 baseline，Day 16 出对比表要用。

- **T2. 新建迁移** `alembic/versions/<rev>_switch_fts_config_to_english.py`
  （`down_revision = 'ef77a147eea7'`，当前 head）
  - `DROP INDEX IF EXISTS ix_chunks_content_fts;`
  - `CREATE INDEX ix_chunks_content_fts ON chunks USING GIN (to_tsvector('english'::regconfig, content));`
  - 对 `retrieval_experiment_chunks` 表**同样处理**（chunk500 实验走这张表，不改等于没改）
  - `downgrade()` 里换回 `'simple'`，保持可回滚

- **T3. 改 `app/services/chunk_search_repository.py`**
  `func.to_tsvector("simple", Chunk.content)` → `"english"`；
  `func.websearch_to_tsquery("simple", query)` → `"english"`。

- **T4. 改 `app/evaluation/postgres_retriever.py`**
  同样两处（第 113–114 行）。建议同时在模块顶层定义
  `FTS_CONFIG = "english"` 常量供两处引用，避免再次漂移。

- **T5. 更新因词干化而变化的测试断言**——命中集合会变，这是改动生效的证据，不是 bug。

### 验收

- **V1.** `python -m alembic upgrade head && python -m alembic current`
  → 输出应为新 revision，无报错。
- **V2.** 索引配置核对：
  ```
  psql -d docurag_dev -c "SELECT indexdef FROM pg_indexes WHERE indexname='ix_chunks_content_fts';"
  ```
  → 应含 `to_tsvector('english'::regconfig, content)`。
- **V3.** `python -m pytest tests/test_chunk_search_repository.py tests/test_experiment_postgres_retriever.py -q`
  → 全绿。若有断言失败，**先确认是不是词干化带来的命中变化**，是则更新断言并在注释里写明原因。
- **V4.** `python -m scripts.run_tests -q --tb=short` → 466 基线无回归。
- **V5.** 重跑评测并对比：
  ```
  python -m scripts.run_postgres_search_evaluation
  ```
  → 六个组合全部重新生成（不再出现 `SKIPPED`）。
  然后对比 `archive_day10/chunk500_overlap50_fts_postgres.json` 与新文件的 `summary`。
  **关注 FTS 通路的 `mrr_at_5`：基线 0.6722。**

### DoD

FTS 通路的新 MRR@5 数值已记录；若下降则回滚（`alembic downgrade -1`）并在
`docs/day15_report.md` 写明「词干化在本语料上无收益」——**负面结论同样是可写进简历的工程判断**。

---

# Day 16 — 扩评测集：15 题 2 篇 → 50+ 题 8–10 篇（10-29，约 5h）

**为什么**：Recall@5 = 1.0 说明题集太简单、已饱和，区分不出策略优劣。
15 题 2 篇论文的数字写在简历上会被面试官一眼看穿。这一步决定你**敢不敢写检索指标**。

### 任务

- **T1. 扩语料**：从 `data/uploads/` 挑 6–8 篇与 audio deepfake 同领域的已上传 PDF，
  通过现有上传接口入库，确认 `parse_status = 'parsed'`。记录新的 document_id 列表。

- **T2. 写新题集** `evaluation/questions/audio_deepfake_v2.json`，沿用现有 schema
  （`question_id` / `query` / `evidence: [{document_id, start_char, end_char}]`）：
  - 保留原 15 条术语题（回归基线，question_id 不变）
  - 新增 ≥20 条**自然语言问句**（如 "Which dataset is used for singing voice deepfake detection?"）
  - 新增 ≥15 条跨文档/多跳题
  - 目标：`question_count >= 50`，覆盖 `>= 8` 个 document_id

- **T3. 解掉 `run_postgres_search_evaluation.py` 的三处硬编码**
  - `QUESTIONS_PATH`（第 27 行）→ 加 `argparse` 参数 `--questions`，默认仍是 v1 路径
  - `verify_inputs()` 第 52、61 行的 `{31, 32}` 断言 → 改为从快照 `document_ids` 动态取
  - `OUTPUT`（第 26 行）→ 加 `--output-dir`，默认 `evaluation/results`
  - 现有 `--force` 不存在，靠 T4 归档解决

- **T4. 建新快照到独立目录**（脚本拒绝覆盖同名文件）
  ```
  python -m scripts.build_search_snapshots --document-ids 31 32 <新id...> --output-dir evaluation/snapshots_v2
  ```
  → 打印 `total_chunks` 与每篇 `text_sha256`，确认与 v1 快照里 31/32 的 hash 一致。

- **T5. 归档** `evaluation/results/*_postgres.json`（Day 15 产出的）到 `archive_day15/`，
  再跑：
  ```
  python -m scripts.run_postgres_search_evaluation --questions evaluation/questions/audio_deepfake_v2.json --output-dir evaluation/results_v2
  ```

- **T6. 出报告**：复制 `scripts/build_day10_report.py` 为 `scripts/build_day16_report.py`，
  改输入目录与输出文件名，去重跑。

### 验收

- **V1.** `python -c "import json;d=json.load(open('evaluation/questions/audio_deepfake_v2.json'));print(len(d), len({e['document_id'] for q in d for e in q['evidence']}))"`
  → 第一个数 ≥ 50，第二个数 ≥ 8。
- **V2.** 评测跑通且 `summary.question_count >= 50`。
- **V3.** **关键判据**：在自然语言题子集上，literal 应当不再一家独大
  （若 literal 仍全面领先，说明题集还是太术语化，回到 T2 加题）。
- **V4.** `docs/day16_report.md` 有完整消融表 + 局限性章节。

### DoD

有一张 **50+ 题 / 8+ 篇论文** 的消融表，且至少一类题上出现策略间的明显分化。

---

# Day 17 — SSE 流式输出（10-30，约 6h）

### 任务

- **T1. 新建** `app/api/agent_stream.py`：`POST /agent/query/stream`，
  `StreamingResponse(media_type="text/event-stream")`。
- **T2. 事件协议**：`step`（节点进出）、`tool_call`、`evidence`、`final`、`error`，
  每条带 `request_id`（复用 `app/core/request_logging.py` 的 `request_id_context`）。
- **T3. 心跳**：每 15s 发 `: keepalive\n\n`，防代理断连。
- **T4. 取消处理**：捕获 `GeneratorExit`，确保生成器退出时释放 DB session。
- **T5. 注册路由**到 `app/main.py` 的 router 循环里（**记得加到那个 tuple 里，否则不带鉴权**）。
- **T6. 保留** 原 `POST /agent/query` 不动，便于对比测试。

### 验收

- **V1.** `curl -N -X POST http://127.0.0.1:8000/agent/query/stream -H "X-API-Key: $K" -H 'Content-Type: application/json' -d '{"question":"..."}'`
  → 事件逐条到达，不是一次性返回。
- **V2.** 中途 `Ctrl-C` 断开 → 服务端日志无 traceback，无连接泄漏。
- **V3.** 新增 `tests/test_agent_stream.py`：断言事件顺序、心跳存在、断开后生成器关闭。
- **V4.** `python -m scripts.run_tests -q --tb=short` 无回归。

### DoD

curl 能看到分步事件；取消不泄漏；有自动化测试覆盖。

---

# Day 18 — LangGraph 持久化与多轮（10-31，约 5h）

### 任务

- **T1.** `app/agent/research_graph.py`：`build_research_graph(..., checkpointer=None)`，
  有 checkpointer 时传入 `graph.compile(checkpointer=checkpointer)`。
  （当前 `graph.compile()` 无参数，`langgraph-checkpoint` 依赖等于没用。）
- **T2.** 接 `langgraph_checkpoint.postgres.PostgresSaver`，用项目现有 `DATABASE_URL`。
- **T3.** `app/schemas/agent.py` 的 `AgentQueryRequest` 加 `thread_id: str | None`。
- **T4.** `app/api/agent.py`：按 `thread_id` 传 `config`，同 id 可续跑追问。
- **T5.** 迁移：checkpointer 自带表，或显式建 `agent_threads` 表记录 `thread_id`、
  `owner_id`（Day 21 之后）、`created_at`。

### 验收

- **V1.** 同一 `thread_id` 第二次调用，能看到上一轮的 `evidence` 被带入 state。
- **V2.** **重启 API 进程后**用同 `thread_id` 仍可恢复（这是持久化的核心判据）。
- **V3.** 不传 `thread_id` 时行为与今天完全一致（向后兼容测试）。
- **V4.** `tests/test_agent_checkpoint.py` 覆盖上述三点。

### DoD

跨进程可恢复的多轮对话，且不破坏单轮行为。

---

# Day 19 — LLM 调用韧性（11-01，约 4h）

### 任务

- **T1.** `app/agent/openai_adapter.py`：用 `tenacity`（已在 requirements 里但从未使用）
  加指数退避重试，**仅对 429 / 5xx / 超时重试**，4xx 业务错误直接抛。
- **T2.** provider 降级：主 provider 连续失败 N 次后切备用，并在日志记 `provider_fallback`。
- **T3.** token 预算：单请求硬上限，超出则中止图执行并返回 `status="budget_exceeded"`，不要 500。
- **T4.** 结构化输出修复重试：`app/agent/fact_extractor.py` 解析失败时把错误信息回喂模型重试一次。
- **T5.** 所有重试落结构化日志 `event: llm_call`，字段与 `tool_executor.py` 里
  `agent_tool_call` 的写法保持一致（call_id / status / duration / error_type）。

### 验收

- **V1.** 用 mock provider 持续返回 429 → 断言重试次数符合预期且最终降级或明确报错。
- **V2.** 构造超预算请求 → 返回 `budget_exceeded`，非 500。
- **V3.** 构造畸形 JSON 输出 → 断言发生了且仅发生一次修复重试。
- **V4.** 全量测试无回归。

### DoD

四类故障（限流、降级、超预算、畸形输出）各有对应测试。

---

# Day 20 — Prompt injection 防护（11-02，约 4h）

### 任务

- **T1. 新建** `app/agent/injection_guard.py`：检测检索内容中的指令注入模式
  （"ignore previous instructions"、角色扮演劫持、伪造的工具调用 JSON 等），
  命中则标记 `flagged` 并降级。
- **T2.** `app/agent/evidence.py`：被 `flagged` 的内容不进入引用链路。
- **T3.** `tests/test_injection_guard.py`：覆盖 ≥5 种注入样本。
- **T4.** 把一条注入样本 PDF 放进 `data/`，做端到端验证。
- **T5.** `README_DocuRAG.md` 安全章节：写明**已验证**的防护范围与**未覆盖**的攻击面。

### 验收

- **V1.** 注入样本无法改变最终答案的引用归属。
- **V2.** 正常论文**零误报**（用 Day 16 的 50 题集回归，指标不下降）。
- **V3.** 全量测试通过。

### DoD

有防护、有测试、有误报率验证、README 里边界说明诚实。

---

# Day 21 — 权限与多租户（11-03，约 7h）

### 任务

- **T1. 迁移**：`users` 表 + `documents.owner_id` + `papers.owner_id`，
  回填现有数据到一个默认用户。
- **T2.** `app/core/auth.py`：新增 JWT 依赖 `get_current_user`，
  与现有 `require_api_key` 并存（后者标 deprecated，不立即删）。
- **T3.** 仓储层强制行级过滤：`app/services/document_repository.py`、
  `app/services/chunk_search_repository.py` 所有查询带 `owner_id`。
- **T4.** `app/api/agent.py`：工具 session 也要按 owner 过滤，
  否则 Agent 能跨用户读证据（**最容易漏的一处**）。
- **T5.** 测试：A 用户访问 B 的 document_id。

### 验收

- **V1.** 跨用户访问 → **404 而不是 403**（403 会泄露资源存在性）。
- **V2.** Agent 工具链无法检索到非本用户的 chunk。
- **V3.** 未带 token → 401；坏 token → 401。
- **V4.** 现有 466 测试需在 `tests/conftest.py` 注入默认用户后全绿。

### DoD

行级隔离在 API 层与 Agent 工具层**都**生效。

---

# Day 22 — Redis 缓存、限流与幂等（11-04，约 5h）

### 任务

- **T1. 新建** `app/core/rate_limit.py`：按 `owner_id` + 端点做 token bucket
  （Redis `INCR` + `EXPIRE`），做成 FastAPI **依赖**而非全局中间件，便于按路由配置。
- **T2.** 检索结果缓存：key = `search:sha256(query|mode|document_id|limit)`，TTL 300s。
- **T3.** 上传幂等：`app/api/papers.py` 支持 `Idempotency-Key` 头，
  Redis `SET NX` 去重，重复提交返回首次的 `task_id`。
- **T4.** 超限返回 429 + `Retry-After`。

### 验收

- **V1.** 同 `Idempotency-Key` 上传两次 → 只生成一个 processing job，第二次返回同一 `task_id`。
- **V2.** 连续请求触发限流 → 429 且带 `Retry-After`。
- **V3.** 相同查询第二次命中缓存（Day 23 之后可从 `/metrics` 观察命中率；
  在此之前用 Redis `KEYS search:*` 人工确认）。
- **V4.** 缓存与限流的 Redis key 都有 TTL，无永久 key。

### DoD

三项能力各有测试；Redis 只增 TTL key。

---

# Day 23 — 可观测性（11-05，约 6h）

### 任务

- **T1. 新建** `app/core/telemetry.py`：OpenTelemetry span 覆盖
  FastAPI → Celery → PostgreSQL → LLM，用 `X-Request-ID` 作 trace 关联键。
- **T2. 迁移** `llm_usage` 表：`request_id`、`provider`、`model`、
  `input_tokens`、`output_tokens`、`latency_ms`、`fallback` 标志。
  在 `app/agent/openai_adapter.py` 统一落库。
- **T3.** `GET /metrics`（Prometheus）：请求计数、P99 直方图、Celery 队列深度、LLM token 累计。
- **T4.** Compose 可选加 `otel-collector`；本地先用 stdout exporter 验证。

### 验收

- **V1.** 一次 `/agent/query` 能串出完整 trace，各 span 共享同一 request_id。
- **V2.** `psql -h 127.0.0.1 -U docurag_migrator -d docurag_dev -c "SELECT count(*) FROM llm_usage;"` → 每次 LLM 调用都有记录。
  （必须显式 `-U`：本机 OS 账号 `administrator` 在 PostgreSQL 里没有同名 role。）
- **V3.** `curl http://127.0.0.1:8000/metrics` → 有指标文本输出。
- **V4.** `/metrics` 需鉴权或仅内网可达（**不要**变成未授权信息泄露面）。

### DoD

trace 打通、成本可查、metrics 可抓、且无新增暴露面。

---

# Day 24 — 分页、错误码、API 版本（11-06，约 4h）

### 任务

- **T1.** 统一分页响应 `{"items": [...], "total": N, "limit": 20, "offset": 0}`，
  应用到 `app/api/documents.py`、`app/api/papers.py`、`app/api/tasks.py`
  （`list_documents()` 现在是 `list_all()` 全量返回）。
- **T2.** 统一错误体 `{"error": {"code","message","request_id"}}`，替换散落的 `detail=` 字符串。
- **T3.** 路由加 `/api/v1` 前缀，旧路径 307 重定向保留一个迭代周期。
- **T4.** Swagger 补错误码文档。

### 验收

- **V1.** 分页游标翻页无重无漏（插入一条新数据后翻页结果稳定，或明确记录 offset 语义的取舍）。
- **V2.** 所有 4xx/5xx 返回统一错误体格式。
- **V3.** 旧路径仍可用（307），新路径正常。
- **V4.** 全量测试通过（测试里大量断言 `detail=`，需批量更新）。

### DoD

接口对外契约统一，旧调用方不 breaking。

---

# Day 25 — PDF 解析质量（11-07，约 5h）

### 任务

- **T1.** `app/services/document_parser.py`：按 PyMuPDF block 坐标排序（先 y 后 x），
  修复多栏论文阅读顺序错乱。
- **T2.** 对 `page.get_text()` 为空的页面打标记，为将来 OCR 兜底留口子。
- **T3.** 挑 3 篇双栏 PDF 做前后对比。

### 验收

- **V1.** 对比改前后同一 PDF 的 chunk 文本，人工确认跨栏句子不再被拆开。
- **V2.** 重跑 Day 16 的 50 题评测集，记录 Recall/MRR 变化（**可能上升也可能下降，都要记**）。
- **V3.** 单栏 PDF 结果不变（无回归）。

### DoD

有 3 篇双栏 PDF 的前后对比证据 + 评测指标变化记录。

---

# Day 26 — 压测与慢查询（11-08，约 5h）

### 任务

- **T1.** 新建 `tests/load/locustfile.py`（或 `scripts/load_test.py`），压 `/search` 与 `/agent/query`。
- **T2.** `EXPLAIN ANALYZE` 分析 FTS 与 trgm 索引实际命中情况，确认 Day 15 的新索引被用到。
- **T3.** 调连接池 `pool_size` / `max_overflow`。
- **T4.** 产出 `docs/perf-report.md`。

### 验收

- **V1.** `EXPLAIN ANALYZE` 输出显示走 `ix_chunks_content_fts`（不是 Seq Scan）。
- **V2.** 压测报告含 QPS、p50/p95/p99、瓶颈定位。
- **V3.** 有优化前/后对比数字——**这是简历上最有说服力的一行**。

### DoD

`docs/perf-report.md` 完成，含可复现的压测命令与结论。

---

# Day 27 — 工程卫生与简历收尾（11-09，约 3h）

### 任务

- **T1.** 核实 `requirements.txt` 里的 `httpcore2` / `httpx2`
  （PyPI 正常包名是 `httpcore` / `httpx`，这两个很可疑），`openai==3.35.1` 一并核对版本真实性。
  确认是误装则删除并重装验证。
- **T2.** `.github/workflows/ci.yml` 加 ruff + mypy + `--cov-fail-under=80`，badge 贴 README。
- **T3.** 更新 `README_DocuRAG.md`：把 Day 14–26 所有量化结果汇成一张总表。

### 验收

- **V1.** `pip check` 无冲突；`python -m scripts.run_tests -q` 在干净虚拟环境下通过。
- **V2.** CI 全绿，覆盖率达标。
- **V3.** README 总表包含：检索指标（Day 10/15/16）、延迟（Day 26）、测试数、CI 状态。

### DoD

依赖干净、CI 有门禁、README 一张表讲清所有数字。

---

## 每天的收尾动作

1. `python -m scripts.run_tests -q --tb=short` 确认无回归。
2. 写 `docs/dayNN_report.md`，沿用 Day 10 / Day 12 的风格，**必须包含局限性章节**——
   诚实的局限性是这个项目最大的可信度来源，不要删。
3. 把当天产出的数字同步进 `README_DocuRAG.md` 的结果总表。

## 执行备注

- 我这边无法执行 WSL 命令（沙箱禁止 `wsl.exe`，Bash 的 PATH 缺 coreutils），
  **所有代码改动请在本机跑测试验证**。
- Day 15 之前先备份数据库：`pg_dump docurag_dev > /tmp/docurag_day14.sql`。
