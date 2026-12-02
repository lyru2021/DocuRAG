## Day 4 — Testing and Transaction Management

### Implemented and Verified

- Added reusable pytest fixtures for the test database, HTTP client, and sample document.
- Used a separate PostgreSQL database (`docurag_test`).
- Implemented transaction isolation with SQLAlchemy SAVEPOINTs.
- Verified document CRUD, HTTP 422/404 responses, and cascading deletion.
- Tested unique constraint violations using PostgreSQL.
- Verified Repository rollback behavior using a mocked commit failure.

### Test Results

- First repeated test run: 13 passed.
- Second repeated test run: 13 passed.
- Test database before and after repeated runs: 0 documents, 0 chunks.
- Transaction tests: 2 passed.

### Technical Notes

**Connection pooling:** Reuses database connections and manages connection availability, reducing repeated connection establishment overhead.

**Database indexing:** Supports efficient record lookup for suitable queries while introducing storage and write-maintenance costs.

**Transaction management:** Successful write operations are committed. Failed operations are rolled back, and Sessions are closed after use.

### Limitations

- Connection pool and index performance have not been benchmarked.
- Tests currently run against a local PostgreSQL instance.
- Redis, file upload, document parsing, and vector search are not yet implemented.


## Day 5 — PDF/TXT Upload and Parsing

### Implemented

- Added `POST /documents/upload` using FastAPI `UploadFile`.
- Restricted uploads to PDF and TXT files with a 10 MiB size limit.
- Implemented PDF text extraction using PyMuPDF and strict UTF-8 TXT decoding.
- Added text cleaning while preserving line and paragraph boundaries.
- Added upload metadata fields through Alembic migration `958f10b430f0`.
- Stored parsed text, media type, file size, SHA-256 hash, UUID, parsing status, and text length in PostgreSQL.
- Added error handling for empty files, unsupported formats, invalid encoding, invalid PDFs, and PDFs without extractable text.
- Used separate service and repository layers for parsing and persistence.

### Verification

- Upload API tests: **10 passed**.
- Manually uploaded a TXT file and a text-based PDF.
- Both uploads created queryable Document records.
- Database text-content inspection and final regression test: pending confirmation.

### Known Limitations

- Scanned PDFs are not supported because OCR has not been implemented.
- PDF extraction may be inaccurate for complex layouts, tables, or formulas.
- Original uploaded files are not persisted; only metadata and extracted text are stored.
- File uploads are limited to 10 MiB.
- SHA-256 is recorded for identification; automatic deduplication is not implemented.
## Day 6 — Chunking and PDF Evidence Mapping

### Implemented

- Fixed-window overlapping text chunking.
- Character-based chunk sizes: 300 and 500.
- Overlap: 50 characters.
- Stored Chunk text, order, and source character offsets.
- Added PDF page extraction with page-specific character offsets.
- Added `document_pages` table and `page_start` / `page_end` fields.
- Implemented cross-page Chunk mapping.
- Preserved transaction-based Chunk replacement.

### Verified Results

- PDF page parsing and Chunk statistics tests: 6 passed.
- ChunkRepository integration tests: 2 passed.
- PDF page persistence and cross-page mapping tests: 2 passed.

### Real Document Statistics

**sample.txt**

- Text length: 167 characters.
- 300/50: 1 Chunk.
- 500/50: 1 Chunk.

**Linux C 指针与内存 Debug 实战任务.pdf**

- Text length: 9,930 characters.
- 300/50: 40 Chunks; average length 297.00 characters.
- 500/50: 22 Chunks; average length 499.09 characters.

### Retrieval Architecture Decision

The project will prioritize structured paper evidence, metadata search, keyword retrieval, and Agent-based tool orchestration.

Embedding and vector search are optional extensions. No Embedding model or vector dimension has been experimentally verified at this stage.

### Limitations

- PDF page numbers refer to physical PDF pages, not printed page labels.
- Character offsets refer to normalized text, not original PDF byte positions.
- Scanned PDFs still require OCR.
- Current fixed-window chunking may split sentences or paragraphs.
- Different chunk configurations are not yet independently persisted.

---

## Day 9 — 检索质量基线与快照

### 实现与验证

- 新增 PostgreSQL 论文级检索与检索质量评估基线。
- 构建检索快照（chunk300/overlap50、chunk500/overlap50），
  快照与问题集均记录 SHA-256 以保证可复现。
- 引入 Evidence Recall@5、Hit@5、MRR@5 三项指标。
- 新增 `app/evaluation/` 模块：`metrics.py`、`schemas.py`、
  `snapshot_builder.py`、`postgres_retriever.py`、`postgres_fusion.py`、
  `literal_retriever.py`。
- 新增 `tests/evaluation/` 三组测试。

### 结果

见 `evaluation/results/README.md`（15 题，Snapshot Literal 口径）。

### 局限

仅两篇论文、15 道关键词定位题；非开放式问答评估；当前数据规模不足以
推断最优切分长度。

---

## Day 10 — 检索策略对比（PostgreSQL）

### 实现与验证

- 对比 PostgreSQL Literal / FTS / Hybrid(RRF) 三种检索策略，
  在 300/50 与 500/50 两种切分下共 6 组配置。
- 记录逐题排名差异、Recall@5 / Hit@5 / MRR@5 与平均延迟。
- 快照 SHA-256 与问题集 SHA-256 已核验。

### 结果

见 `evaluation/results/README_day10.md`。

### 工程结论

保留 Metadata、Literal、FTS 与显式 Hybrid 四类检索能力；
**暂不根据小样本结果调整生产默认路由**；后续优先扩大查询类型与论文数量，
再评估自动策略选择。

### 局限

见报告的局限性；后续 P1-1 的 FTS OR 实验未通过护栏，默认保持关闭。

---

## Day 12 — 多步研究 Agent 与真实评估

### 实现

LangGraph 多步研究流程：规划 → 检索 → 字段分类 → 事实抽取（DeepSeek）
→ 引文校验 → 证据覆盖判定 → 补充检索（至多 1 轮）→ 证据复核
→ 最终证据矩阵 → 报告渲染。

安全与资源限制：每题至多 5 次工具调用、至多 1 轮补充检索、
检索工具走只读短事务、模型提出的引用必须匹配本轮检索到的证据、
无效引文被拒绝、单点失败不擦除已取得的证据。

### 真实执行结果（5 题）

| 题目 | 工具调用 | 补充轮次 | 引文通过 | 引文拒绝 | Token |
|---|---:|---:|---:|---:|---:|
| Q1 | 3 | 1 | 11 | 2 | 12,478 |
| Q2 | 3 | 1 | 9 | 0 | 8,132 |
| Q3 | 5 | 1 | 10 | 3 | 15,869 |
| Q4 | 5 | 1 | 12 | 3 | 14,876 |
| Q5 | 5 | 1 | 4 | 0 | 5,719 |
| **合计** | **21** | **5** | **46** | **8** | **57,074** |

引文精确匹配通过率 **46/54 = 85.2%**。该指标衡量模型提出的引文是否
匹配检索到的原文，**不是**答案准确率。

详见 `docs/day12_report.md`。

---

## Day 13 — Docker 端到端演示（合成数据）

- 使用**合成、非发表**PDF 完成端到端工程演示。
- 异步提交 HTTP 202；Celery 任务首次即 completed；解析出 3 个带页码引用的
  Chunk；Literal 检索命中 1 条；证据定位到 演示文档 1 / Chunk 1 / 第 1 页；
  默认 Mock Agent 返回 1 次 Mock 调用、0 次工具调用；
  脚本化 Mock → 真实 PostgreSQL 工具链完成 1 次 `search_chunks`；
  `X-Request-ID` 写入 Docker JSON 日志。
- 演示脚本：`evaluation/demo/run_agent_tool_demo.py`。

### 局限

该脚本**假定数据库已存在 ID 为 1 的合成演示文档与预期 Chunk**，
尚不是全新安装即可一条命令复现的演示。固定脚本答案不应被理解为
独立生成或已验证的模型结论。

---

## M6-C — 90 题真实模型评估基线（冻结）

### 概述

以真实模型（DeepSeek）在 `/agent/query` 端点执行 90 题全部题目，
冻结于 2026 年 11 月。**这是当前最重要的评估基线**，取代 Day 12 的
5 题运行。

完整指标见 `evaluation/results/README_m6c.md`，原始记录见
`evaluation/results/agent_quality_m6c_manifest.json`。

### 关键结论

- Agent Evidence Recall（微平均）54.24%（64/118）。
- Citation Validity 85.21%（651/764）；Page Accuracy 98.43%。
- 应回答题自动误拒率 0%。
- 人工审核：90 题全审，主张有证据支持 79、不支持 0、不确定 11。
- 命中工具调用上限 72/90 题，forced_answer 38/90 —— **这是当前最主要的
  质量瓶颈**。
- 阶段目标 77/118（65.25%）与 89/118（75.42%）**尚未实测达成**。

### 重要口径提醒

人工审核与自动规则分母不同，不可互换。完整性仅 10 题有明确判定，
不能简化为"完整率 60%"。

---

## Phase 1 — 成对实验准备与 Collector 对照

### 当前状态：BLOCKED

- 已完成阶段一成对实验方案、Candidate Trace 验收报告与 fallback 单变量测试
  （6 项通过）。
- 已完成三种 Collector 的固定候选对照：A（旧版先到先得）、B（多样性优先）、
  C（当前保守修正）。
- **最近一次完整 pytest：985 passed、6 failed、6 warnings。**
  六项失败是既有 Collector 测试的契约与当前保守策略冲突，
  **未删除、未跳过、未放宽**。

### 尚无可靠数据的指标

- 当前代码在完整 90 题上的 Evidence Recall 与 Citation Validity。
- 与无 fallback 控制组在同语料、同模型下的成对收益。
- 新答案的人工事实支持、无关证据比例、`must_not` 违反、回答完整性。
- 新方案真实运行的 Token / 费用 / 端到端 P95。
- 30 条候选的人审质量（当前均为 `unreviewed / not_evaluated`）。
- 正式 A/B 可接受的 P95 / Token / 费用阈值（需先测同环境基线波动）。

详见 `docs/p1-1-phase1-paired-experiment.md` 与
`docs/p1-1-candidate-trace-acceptance.md`。
