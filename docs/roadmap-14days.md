# DocuRAG 简历竞争力升级 · 14 天冲刺排期

目标岗位：后端开发 / Agent 开发。
目标产出：把项目从"工程完整的学习项目"升级为"有量化结果的 RAG Agent 系统"，并能在面试中逐条讲出取舍。

假设每天投入 4~6 小时。每天的任务都包含**目标 / 具体改动 / 验收标准 / 简历收益**四段，验收标准写成可执行的检查项，做完打勾即可。

---

## Day 0 · 前置检查（不计入 14 天，约 1 小时）

在动手前先把环境事实确认清楚，否则后面几天的标注集会白做。

**目标**：确认库里到底有哪些文档、多少 chunk、document_id 是多少。

**具体改动**：无代码改动，只做查询与记录。

```bash
docker compose --env-file .env.docker exec -T postgres \
  psql -U docurag -d docurag -c \
  "SELECT id, title, status FROM documents ORDER BY id LIMIT 50;"

docker compose --env-file .env.docker exec -T postgres \
  psql -U docurag -d docurag -c \
  "SELECT document_id, count(*) FROM chunks GROUP BY document_id ORDER BY 1;"
```

**验收标准**

- [ ] 记下已成功解析（`status` 正常）的 document_id 清单
- [ ] 记下每个文档的 chunk 数量
- [ ] 确认 `evaluation/questions/audio_deepfake_15.json` 里的 document_id 31 / 32 仍然存在
- [ ] 把结论写进本文件末尾的「环境事实」小节，后面几天都引用它

**风险**：如果库里只有 1~2 篇文档，Day 2 的标注集规模上不去，需要先批量入库 10~20 篇 PDF（`data/` 下有 676 篇可用）。这一步若需要额外时间，单独加一天。

---

## Day 1 · 工程卫生收口

**目标**：让面试官点开仓库的前 30 秒不扣分。

**具体改动**

1. 删除或改写一个过时的 `README.md`——它还写着 "Text embeddings / pgvector / Redis caching 均为 Planned"，与 `README_DocuRAG.md`（Day 13）直接冲突。最省事的做法：把 `README.md` 内容替换为指向 `README_DocuRAG.md` 的简短说明，**Day 13 再统一重写**。
2. `requirements.txt` 清理：
   - 核对并移除可疑包 `httpcore2==2.14.0`、`httpx2==2.14.0`（这两个 PyPI 包名不正常，疑似误装）
   - 核对 `openai==3.35.1` 是否为实际使用版本
   - 把手动罗列的传递依赖（jiter / sniffio / distro / orjson / xxhash 等）删掉，只保留直接依赖，改由 lock 文件锁定
3. CI 加门禁：`.github/workflows/ci.yml` 在 `Run automated tests` 之前插入 ruff、mypy 两步，测试命令加覆盖率下限。

```yaml
      - name: Lint and type check
        run: |
          python -m pip install ruff mypy
          python -m ruff check app scripts tests
          python -m mypy app --ignore-missing-imports
```

**验收标准**

- [ ] `README.md` 不再包含过时的 "Planned Features" 列表
- [ ] `pip check` 通过，`requirements.txt` 里没有带 `2` 后缀的异常包名
- [ ] CI 全绿，且有 ruff / mypy / coverage 三个检查步骤
- [ ] 本地跑 `python -m scripts.run_tests -q --tb=short` 仍为全绿（466+）

**简历收益**：不直接加分，但"CI 带静态检查与覆盖率门禁"是后端岗的基本盘，缺失会被扣分。

---

## Day 2 · 检索评测标注集 v1

**目标**：把 15 条关键词式 query 升级成 40 条以上**自然语言问句 + gold chunk_id**，这是后面所有量化结论的地基。

**具体改动**

1. 新建 `evaluation/questions/golden_v1.json`，格式：

```json
[
  {
    "question_id": "n001",
    "query": "这篇论文在音频特征提取阶段用的是什么特征表示？",
    "gold": [
      {"document_id": 31, "chunk_id": 12},
      {"document_id": 31, "chunk_id": 13}
    ]
  }
]
```

2. 新建 `scripts/offset_to_chunk.py`：把现有 `audio_deepfake_15.json` 的 `start_char/end_char` 映射成 `chunk_id`（利用 chunks 表已有的字符偏移字段），一次性迁移旧标注，不手工重标。
3. 人工补写 25~30 条自然语言问句，覆盖：方法、数据集、指标、结论、局限、对比实验六类。每类 4~5 条。

**关键判断**：现有 15 条都是 `"AUC"`、`"98.75%"` 这类关键词片段，**对 literal/FTS 天然有利、对向量检索不公平**，跑出来的对比表没有说服力。所以必须换成真实问句，否则 Day 7 的"向量检索提升 X%"会被面试官一眼看穿。

**验收标准**

- [ ] `golden_v1.json` 至少 40 条，全部带 `chunk_id`（不是 char offset）
- [ ] 六类问题各不少于 4 条
- [ ] 写一个校验脚本，断言每条 gold 的 `chunk_id` 在库里真实存在
- [ ] 旧文件 `audio_deepfake_15.json` 保留，不删除（它是真实历史记录）

**简历收益**：这是整个冲刺的枢纽。有了它，Day 3/4/7 才能产出可写的数字。

---

## Day 3 · 检索指标脚本

**目标**：跑出 Recall@K / MRR@10 / nDCG@10，建立 baseline。

**具体改动**

1. 新建 `scripts/run_retrieval_benchmark.py`：
   - 读 `golden_v1.json`
   - 对每条 query 调用现有检索链路（复用 `app/services/search_orchestrator.py` 或 `app/evaluation/postgres_retriever.py`，**不要重写检索逻辑**）
   - 支持 `--mode literal|fts|hybrid`、`--topk 5,10,20` 参数
   - 输出 JSON + Markdown 两版结果到 `evaluation/results/benchmark_v1/`
2. 在 `app/evaluation/metrics.py` 里补 `recall_at_k`、`mrr_at_k`、`ndcg_at_k` 三个纯函数，并配单元测试。
3. 跑第一版 baseline（仅 literal / fts，此时还没有向量）。

**验收标准**

- [ ] 三个指标函数各有单测，覆盖：全命中、全未命中、部分命中、多 gold
- [ ] `run_retrieval_benchmark.py --mode fts --topk 10` 能跑通并输出表格
- [ ] 结果同时落 JSON（机器可读）和 Markdown（给人看）
- [ ] baseline 数字记录进 `docs/retrieval-benchmark.md`

**简历收益**：`app/evaluation/metrics.py` 里的指标实现 + 单测，是可以现场讲的代码。

---

## Day 4 · 消融实验与首份量化报告

**目标**：产出第一张能写进简历的对比表。

**具体改动**

1. 跑完整消融矩阵：chunk 300/500 × top_k 5/10/20 × mode literal/fts/hybrid（此时 hybrid = literal + FTS 的 RRF 融合）。
2. 新建 `docs/retrieval-benchmark.md`，包含：
   - 实验设置（语料规模、chunk 参数、标注集规模与来源）
   - 主结果表
   - **局限性声明**（标注集由本人标注、存在标注偏差；query 分布偏向事实型问题）
3. 把结论回填进 `README_DocuRAG.md` 的 Evaluation 小节。

**验收标准**

- [ ] 表格至少 18 个单元格（2 chunk × 3 topk × 3 mode）
- [ ] 明确写出 baseline 最优组合，以及 hybrid 相对最优单路的提升幅度
- [ ] 局限性段落存在且具体（不要只写"仍有不足"）
- [ ] 所有数字可复现：README 里给出重跑命令

**简历收益**：**这一天是整个冲刺性价比最高的一天**。你终于有了 "Recall@10 从 X 提升到 Y" 这种句子。

---

## Day 5 · pgvector 迁移与 schema

**目标**：把向量能力落到 schema 层，但不急着接业务。

**具体改动**

1. 新建 Alembic 迁移（沿用现有 14 个迁移的命名风格）：
   - `CREATE EXTENSION IF NOT EXISTS vector`
   - `chunks` 表加 `embedding vector(1024)`（维度按选定模型定，bge-m3 是 1024）
   - 加 IVFFlat 或 HNSW 索引（数据量大用 HNSW，小样本用 IVFFlat 即可）
   - 加 `embedding_model`、`embedded_at` 两列，**记录模型版本**——这点很重要，换模型时能定位哪些向量是旧的
2. `app/core/config.py` 加 `EMBEDDING_PROVIDER`、`EMBEDDING_MODEL`、`EMBEDDING_BATCH_SIZE`。
3. 迁移必须能在 CI 的干净库上跑通（CI 用的已经是 `pgvector/pgvector:pg16`，确认 extension 可创建）。

**验收标准**

- [ ] `alembic upgrade head` 在干净库上成功
- [ ] CI 的迁移校验步骤加上 `vector` extension 的存在性断言
- [ ] 迁移可逆（`alembic downgrade -1` 不报错）
- [ ] 单元测试覆盖新列默认值

**简历收益**：迁移 + 模型版本追踪，体现"做过线上演进"的意识。

---

## Day 6 · Embedding 服务与离线回填

**目标**：存量 chunk 全部向量化，且过程可重跑、可中断。

**具体改动**

1. 新建 `app/services/embedding_service.py`：provider 抽象（local bge-m3 / API）、批量调用、失败重试、结果校验（维度断言）。
2. 新建 `app/worker/embedding_tasks.py`：Celery 任务按 chunk 批次回填，**复用已有的租约心跳与重试模式**（参考 `app/worker/paper_tasks.py`，不要另起一套）。
3. 新建 `scripts/backfill_embeddings.py`：命令行入口，支持 `--document-id`、`--batch-size`、`--dry-run`。
4. 任务必须幂等：重复跑只补缺失的，不重复计费。

**验收标准**

- [ ] 全量回填后，`SELECT count(*) FROM chunks WHERE embedding IS NULL` 为 0
- [ ] 中断后重跑不会重复处理已完成的 chunk
- [ ] 至少 3 个单测：批量切分、维度不匹配报错、空文本跳过
- [ ] 回填耗时与成本记录进 `docs/retrieval-benchmark.md`（成本意识是加分项）

**简历收益**：异步任务 + 幂等回填，是后端岗熟悉的题型，且你已有 Celery 基建可复用。

---

## Day 7 · 向量检索接入 RRF 融合

**目标**：让 hybrid 真正变成三路融合，重跑 Day 4 的矩阵。

**具体改动**

1. 新建 `app/services/vector_retriever.py`，与现有 `retrievers.py` 的接口保持一致。
2. `app/services/rrf_fusion.py` 扩成三路（现为 literal + FTS 两路），注意 RRF 的 k 常数取值要有依据、写进注释。
3. `app/schemas/search.py` 的 mode 枚举加 `vector`；`search_orchestrator.py` 增加路由分支。
4. **重跑 Day 4 的完整消融矩阵**，新旧对比写进同一张表。

**验收标准**

- [ ] `mode=vector` 与 `mode=hybrid` 都能通过 API 返回结果
- [ ] 三路融合的单测覆盖：某一路为空、三路全为空、ID 冲突去重
- [ ] 新表格里能直接读出向量检索带来的增量
- [ ] 若向量检索没有提升，**如实写出并分析原因**（多半是标注集 query 太短或语料太小）——诚实分析比虚报数字更值钱

**简历收益**：`hybrid retrieval (BM25 + dense) with RRF fusion` 是 RAG 岗的标准术语，配上真实数字才成立。

---

## Day 8 · 缓冲与稳定化

**目标**：把前 7 天的东西固化，别让技术债滚到第二周。

**具体改动**

1. 补齐新增模块的单测，把覆盖率拉回 80% 以上。
2. 修 ruff / mypy 报出的所有问题（Day 1 加的门禁现在应该已经有报错了）。
3. 更新 `README_DocuRAG.md`：把 "Not implemented" 里的 "Vector embeddings / pgvector similarity retrieval" 划掉，改成实际状态与指标。
4. 提交一份清晰的 PR / commit 序列，让 git 历史能体现 7 天的递进。

**验收标准**

- [ ] CI 全绿，覆盖率达标
- [ ] README 不再声明向量检索未实现
- [ ] `git log` 能看出按天推进的结构

**简历收益**：一个干净的、可追溯的 commit 历史本身就是加分项。

---

## Day 9 · Agent 流式输出（SSE）

**目标**：把 `/agent/query` 从同步阻塞改成事件流。

**具体改动**

1. `app/api/agent.py` 新增 `POST /agent/query/stream`，返回 `StreamingResponse`（`media_type="text/event-stream"`）。
2. 定义事件类型：`step`（节点进入/退出）、`tool_call`（工具名、状态、耗时）、`token`（最终答案增量）、`done`（含完整证据）、`error`。
3. 改造 `research_graph.py`，支持节点回调，把内部状态推给 SSE 生成器。
4. 心跳与断开处理：客户端断开时取消图执行，避免 LLM 白烧钱。

**验收标准**

- [ ] `curl -N` 能看到逐个事件流式抵达，不是一次性返回
- [ ] 客户端中途断开后，服务端不再继续调用 LLM（写一个测试证明）
- [ ] 事件格式有 schema 定义，并有单测校验序列化
- [ ] 原 `/agent/query` 保持可用（向后兼容）

**简历收益**：Agent 岗高频考点。能讲清背压、断开取消、事件 schema，就是区分度。

---

## Day 10 · 长任务异步化

**目标**：研究流程超过 30 秒时不应占住 HTTP 连接。

**具体改动**

1. `POST /agent/research` 返回 202 + `task_id`，由 Celery 执行完整图。
2. 复用 `processing_jobs` 表的设计思路（租约、心跳、恢复、唯一活跃任务索引），新建 `research_jobs` 或复用同一张表加 `job_type` 字段。
3. 状态查询 `GET /agent/research/{task_id}`；可选：SSE 订阅同一 task_id 的进度。
4. `beat` 里加恢复任务，处理 worker 崩溃导致的悬挂作业。

**验收标准**

- [ ] 提交后立刻返回 202，不阻塞
- [ ] 杀掉 worker 后重启，任务能被 beat 恢复（写集成测试）
- [ ] 重复提交同一 question + idempotency key 不会产生第二个任务

**简历收益**：与你已有的 Celery 基建形成呼应，能讲"为什么选异步而不是加长超时"。

---

## Day 11 · LangGraph 持久化与多轮

**目标**：让研究流程可跨请求续跑、可多轮追问。

**具体改动**

1. `research_graph.py` 的 `graph.compile()` 传入 `PostgresSaver` checkpointer（依赖 `langgraph-checkpoint` 已装但未使用）。
2. `app/schemas/agent.py` 加 `thread_id`；多轮追问复用同一 thread 的检索结果与证据矩阵。
3. 新建 `research_threads` 相关的查询接口：`GET /agent/threads/{thread_id}` 返回历史步骤。
4. 状态膨胀控制：证据列表设上限，避免长会话把 state 撑爆。

**验收标准**

- [ ] 同一 `thread_id` 的第二次提问能读到第一次的证据
- [ ] 服务重启后，未完成的研究流程能从检查点继续
- [ ] 单测覆盖：checkpoint 存取、状态上限截断
- [ ] 明确记录哪些字段进 checkpoint、哪些不进（大对象不应序列化进库）

**简历收益**：`interrupt` / 断点续跑 / 长会话状态管理，是 Agent 岗的核心区分点。

---

## Day 12 · Human-in-the-loop 中断

**目标**：证据不足时暂停，交人工确认，而不是硬编一个答案。

**具体改动**

1. 在 `evidence_judge` 节点后加 `interrupt_before`，当 `sufficient_quote_coverage == False` 且已用尽补检轮次时暂停。
2. 新增 `POST /agent/research/{task_id}/resume`，接受人工决策：补充关键词 / 接受现有证据 / 终止。
3. `research_state.py` 记录人类决策，让它进入最终报告的可追溯链。

**验收标准**

- [ ] 低覆盖度场景下图确实暂停，不自动作答
- [ ] resume 后能从暂停点继续，不重跑已完成节点
- [ ] 人工决策被写进最终报告
- [ ] 单测：暂停条件、resume 状态合并、重复 resume 的幂等

**简历收益**：这是"Agent 工程"区别于"调 API"的关键设计，面试讲这一个点能撑五分钟。

---

## Day 13 · LLM 韧性与成本治理

**目标**：让模型调用在失败和超支时可控。

**具体改动**

1. `requirements.txt` 里已有 `tenacity` 但从没用过——用它给 `openai_adapter.py` 加指数退避重试，只对可重试错误（超时、429、5xx）重试。
2. Provider 降级：主 provider 连续失败时切备用，但**必须显式配置才启用**，不要静默降级（现有代码对此有正确意识，保持）。
3. 结构化输出修复：`fact_extractor.py` 解析失败时，把错误回喂模型重试一次，仍失败才报错。
4. Token 预算：单次请求与单日总量上限，超限直接拒绝并记日志。
5. 新建 `llm_usage` 表（迁移）：记录 request_id、provider、model、input/output token、耗时、估算成本。

**验收标准**

- [ ] 模拟 429 能观察到退避重试，且重试次数有上限
- [ ] token 超限请求被拒绝，不产生费用
- [ ] `llm_usage` 表能按天聚合出成本报表
- [ ] 单测覆盖：重试次数上限、不可重试错误直接失败、预算边界

**简历收益**：成本治理是 Agent 岗最容易被问到的工程问题，绝大多数候选人答不上来。

---

## Day 14 · 权限、限流与最终包装

**目标**：收口后端硬考点，并把 14 天的成果写进简历语言。

**具体改动**

1. 权限：新建 `users` 表（迁移），`documents` / `chunks` 查询加 `owner_id` 行级过滤，仓储层强制注入（不能靠调用方自觉）。保留 API Key 作为服务间调用通道，新增 JWT 作为用户身份，两者并存。
2. 限流：Redis 令牌桶，按 user_id + endpoint 维度，返回 `429` 与 `Retry-After`。
3. `llm_usage` 与限流共用 Redis，但要区分 key 前缀与 TTL。
4. **重写 `README_DocuRAG.md`**：加 TL;DR 亮点段、更新架构图（补上 vector、SSE、checkpointer）、替换评估表格、更新局限性。
5. 新建 `docs/resume-bullets.md`：把 14 天的成果改写成 4~6 条简历 bullet，每条带数字与可讲的取舍点。

**验收标准**

- [ ] 用户 A 的 token 拿不到用户 B 的文档（集成测试证明）
- [ ] 限流生效，429 响应带 `Retry-After`
- [ ] README 架构图与代码现状一致
- [ ] 简历 bullet 里每条都有一个具体数字

**简历收益**：多租户隔离 + 限流是后端岗的及格线；`resume-bullets.md` 是把工程翻译成面试语言的最后一步。

---

## 第二周之后（可选，按岗位侧重选做）

| 天数 | 主题 | 说明 |
|---|---|---|
| Day 15-16 | 权限收尾 | OAuth2 密码流 / API Key 轮换、审计日志 |
| Day 17 | 缓存层 | Redis 缓存检索结果与 embedding，含失效策略 |
| Day 18 | 可观测性 | OpenTelemetry 打通 FastAPI → Celery → PG → LLM，Prometheus `/metrics` |
| Day 19 | 压测 | locust/k6 出 QPS 与 p50/p95/p99，`EXPLAIN ANALYZE` 慢查询优化 |
| Day 20 | PDF 解析质量 | 接 MinerU/docling 或按 block 坐标排序，修多栏阅读顺序；重跑检索指标看提升 |
| Day 21 | Prompt injection 防护 | 构造对抗用例（chunk 内埋注入指令），证明证据链不被劫持 |

---

## 环境事实（Day 0 填写）

- 已解析文档 ID 清单：
- 各文档 chunk 数量：
- document 31 / 32 是否存在：
- 数据库：`docurag`（Docker Compose） / 测试库 `docurag_test`

---

## 排期原则说明

1. **Day 2-4 优先于 Day 5-7**：先有度量再有优化。没有标注集就去上向量检索，等于闭眼调参，最后既说不清提升，也无法在面试中自证。
2. **每天必须有可勾选的验收标准**：无法验证的进度不算进度。
3. **诚实优先于好看**：如果向量检索没带来提升，如实写并分析原因。面试官更在意你能否诊断问题，而不是数字好不好看。
4. **Day 8 是缓冲日**：不要跳过。第二周的复杂度明显高于第一周，带着未修的 lint 报错和缺失的测试进入 Day 9 会很痛苦。
