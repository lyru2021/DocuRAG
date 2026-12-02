# DocuRAG

## 中文摘要

面向科研论文的**可追溯检索与研究 Agent 后端**。上传 PDF → 异步解析并切分 →
PostgreSQL 全文检索 → Agent 多轮取证 → 生成附带证据定位的回答。

**当前评估基线（M6-C，90 题真实模型，冻结于 2026-11）**

| 指标 | 数值 | 说明 |
|---|---:|---|
| 引用声明总数 | 764 | 模型在回答中解析出的引用声明 |
| 可定位引用 | 651 | 能在证据池中匹配到出处 |
| Citation Validity | 85.21% | 引用可定位率（**不代表引文语义正确**） |
| Page Accuracy | 98.43% | 页码正确率（含页码容差） |
| 应答题自动误拒率 | 0% | 该回答的问题不会乱拒 |

> 口径说明：上述为**当前冻结基线**，尚未达到既定目标（阶段一 65.25%，
> 阶段二 75.42%）。Citation Validity 仅证明引用可定位，**不证明引文
> 真实支持了回答中的事实**。详见 `evaluation/results/README_m6c.md`。
>
> **尚未实现**：向量检索 / pgvector 语义召回、扫描件 OCR、多用户文档权限、
> 语义正确性验证。这些边界在 README 各节均已明确标注。


**A source-aware document retrieval and research-agent backend built with FastAPI, PostgreSQL, Celery, and LangGraph.**

DocuRAG ingests academic PDFs, extracts page-linked text, splits it into searchable chunks, and exposes evidence retrieval through HTTP APIs and bounded research-agent tools. The project prioritizes traceable evidence, controlled tool execution, reproducible tests, and local-first deployment.

> **Project status:** Working Docker Compose backend with asynchronous PDF processing, PostgreSQL text search, API-key authentication, request tracing, automated CI, and a separately validated scripted-Mock Agent → real-database tool chain. Semantic answer accuracy and vector search are **not** claimed.

## Features

- **Document ingestion:** Upload PDF documents; extract text with page mapping, character offsets, and chunk overlap. Synchronous document upload also supports TXT files.
- **Asynchronous processing:** FastAPI accepts PDF uploads, Redis brokers jobs, Celery workers parse and persist results, and Celery Beat helps recover pending work.
- **Evidence-aware storage:** PostgreSQL stores documents, paper metadata, page text, chunks, and processing-job records. Original PDF files are retained in a shared Docker volume.
- **Text retrieval:** PostgreSQL-backed literal and full-text search (FTS), plus paper metadata queries and exact chunk-evidence lookup.
- **Bounded research agent:** Whitelisted `search_papers`, `search_chunks`, and `get_evidence` tools; validated arguments, call budgets, read-only database transactions, and per-query SQL statement timeouts.
- **Multi-step research workflow:** A LangGraph-based pipeline for cross-paper retrieval, structured fact extraction, exact-quote checks, evidence coverage assessment, and a bounded supplementary retrieval round.
- **Operational safeguards:** API-key authentication on business endpoints, `X-Request-ID` tracing, structured HTTP logs, migration-controlled schemas, and isolated automated tests.
- **CI:** GitHub Actions provisions a fresh PostgreSQL/Redis test environment, applies Alembic migrations, and runs the test suite without a paid LLM provider.

### Not implemented or not yet established

Vector embeddings / pgvector similarity retrieval, OCR for image-only or scanned PDFs, production-grade multi-user authorization and document ownership, and independently validated semantic correctness of research answers are **not** currently established features. The PostgreSQL Docker image includes pgvector, but image support alone does not imply vector retrieval is implemented.

The absence of vector retrieval is a **deliberate design decision**, not an unfinished task. The evaluated query workload is terminology-shaped, where term-matching retrieval already reaches full evidence recall; see [Retrieval quality evaluation](#retrieval-quality-evaluation) for the measurements behind this choice.

## Architecture

```mermaid
flowchart TD
    Client[Client / Swagger UI] --> API[FastAPI + API Key + Request ID]
    API --> DB[(PostgreSQL: metadata, pages, chunks, jobs)]
    API --> Redis[(Redis broker)]
    Redis --> Worker[Celery Worker: PDF processing]
    Beat[Celery Beat: scheduled recovery] --> Redis
    Worker --> DB
    API --> Agent[Research Agent / LangGraph workflows]
    Agent --> Executor[ToolRegistry + ToolExecutor]
    Executor --> DB
    Agent --> LLM[Mock / configured model adapter]
    API --> Volume[(Shared PDF volume)]
    Worker --> Volume
```

Docker Compose runs six services: `postgres`, `redis`, `migrate` (one-shot Alembic upgrade), `api`, `worker`, and `beat`. PostgreSQL and Redis are internal-only in the supplied Compose configuration; the API is published to `127.0.0.1:8000`.

## Technology stack

| Layer | Technology |
|---|---|
| API and validation | Python 3.11, FastAPI, Pydantic |
| Database | PostgreSQL 16, SQLAlchemy, Alembic |
| Search | PostgreSQL literal matching and full-text search (`pg_trgm` indexes) |
| Asynchronous jobs | Redis 7, Celery worker, Celery Beat |
| PDF processing | PyMuPDF |
| Research workflow | LangGraph, bounded tool executor, Mock / optional model adapters |
| Testing / CI | pytest, GitHub Actions |
| Deployment | Docker, Docker Compose, named volumes |

## Quick start: Docker Compose

**Prerequisites:** Docker with Compose support, Git, and a checked-out copy of this repository. Under Windows, WSL Ubuntu with Docker Desktop WSL integration is supported.

1. **Prepare local Docker configuration.** Create `.env.docker` in the repository root. It is intentionally local and **must not be committed**. For a new local installation, the following snippet generates a random hex-only password and API key and writes a suitable configuration:

   ```bash
   python3 - <<'PY'
   from pathlib import Path
   import secrets

   path = Path('.env.docker')
   if path.exists():
       raise SystemExit('.env.docker already exists; leave its current credentials unchanged')

   password = secrets.token_hex(16)
   key = secrets.token_hex(32)
   db_url = f'postgresql+psycopg://docurag:{password}@postgres:5432/docurag'
   path.write_text(
       '\n'.join([
           'POSTGRES_DB=docurag',
           'POSTGRES_USER=docurag',
           f'POSTGRES_PASSWORD={password}',
           f'DATABASE_URL={db_url}',
           f'MIGRATION_DATABASE_URL={db_url}',
           'REDIS_URL=redis://redis:6379/0',
           'APP_ENV=development',
           'DEBUG=false',
           'LLM_PROVIDER=mock',
           'AUTH_ENABLED=true',
           f'DOCURAG_API_KEY={key}',
           '',
       ]), encoding='utf-8',
   )
   path.chmod(0o600)
   print('Created .env.docker with random local credentials; values not printed')
   PY
   ```

   Keep `DATABASE_URL` and `MIGRATION_DATABASE_URL` pointed at the same intended database. If reusing a persistent PostgreSQL volume, **do not change its password in `.env.docker` without also updating the actual database credentials**.

2. **Build the application image** (the current Compose file uses an image tag; it does not contain a `build:` directive):

   ```bash
   docker build -t docurag:day13 .
   ```

3. **Start the stack:**

   ```bash
   docker compose --env-file .env.docker up -d
   docker compose --env-file .env.docker ps
   curl -i http://127.0.0.1:8000/health
   ```

   The `migrate` service is expected to exit successfully after `alembic upgrade head`; the long-running services should remain healthy/running. API documentation is available at <http://127.0.0.1:8000/docs>.

4. **Inspect logs and stop without deleting data:**

   ```bash
   docker compose --env-file .env.docker logs --tail=100 api worker beat
   docker compose --env-file .env.docker down
   ```

   **Do not use `down -v`** unless you explicitly intend to delete the PostgreSQL, Redis, and uploaded-PDF volumes.

### Authentication

Business endpoints require an `X-API-Key` request header. `/health` is intentionally public. For the examples below, supply your key locally without printing it:

```bash
read -r -s -p 'DocuRAG API key: ' DOCURAG_API_KEY; echo
```

Paste the value of `DOCURAG_API_KEY` from your **local** `.env.docker`; do not put a real key in a Git commit, screenshot, issue, or documentation example.

## API examples

**1. Upload a PDF asynchronously** (`multipart/form-data`, max 10 MiB):

```bash
curl -sS -X POST http://127.0.0.1:8000/papers/upload \
  -H "X-API-Key: $DOCURAG_API_KEY" \
  -H 'X-Request-ID: demo-upload-001' \
  -F 'file=@/path/to/your-paper.pdf;type=application/pdf'
```

A successful request returns HTTP **202** with a `document_id`, `task_id`, and `status` (typically `pending` at submission). Submission is **not** equivalent to completed parsing.

**2. Poll the processing job:**

```bash
curl -sS "http://127.0.0.1:8000/tasks/<TASK_ID>" \
  -H "X-API-Key: $DOCURAG_API_KEY"
```

Wait until `status` is `completed` before searching. Check `error_type` and worker logs if processing fails.

**3. Inspect parsed chunks and pages:**

```bash
curl -sS "http://127.0.0.1:8000/papers/<DOCUMENT_ID>/chunks" \
  -H "X-API-Key: $DOCURAG_API_KEY"
```

**4. Search the uploaded text:**

```bash
curl -sS -X POST http://127.0.0.1:8000/search \
  -H "X-API-Key: $DOCURAG_API_KEY" \
  -H 'Content-Type: application/json' \
  -H 'X-Request-ID: demo-search-001' \
  -d '{"query":"spectrogram","mode":"literal","document_id":1,"limit":5}'
```

Replace `document_id` with the value returned by your upload. Search modes currently exposed by this endpoint are `literal` and `fts`; inspect `/docs` for request details. Search results can include `document_id`, `chunk_id`, page range, content, and `retrieval_source`.

**5. Call the agent endpoint:**

```bash
curl -sS -X POST http://127.0.0.1:8000/agent/query \
  -H "X-API-Key: $DOCURAG_API_KEY" \
  -H 'Content-Type: application/json' \
  -H 'X-Request-ID: demo-agent-001' \
  -d '{"question":"What method does this paper use?"}'
```

With the default `LLM_PROVIDER=mock`, the API deliberately returns a canned final answer, with **zero tool calls and no evidence**. This checks API wiring, not genuine retrieval-based reasoning. A separate scripted-Mock harness can explicitly request registered tools and exercise the real database chain.

Additional endpoints include document CRUD, synchronous `/documents/upload`, paper metadata queries, PDF retrieval, evidence lookup, task retry, and orchestrated retrieval; refer to `/docs` for their authoritative schemas.

## Current evaluation baseline (M6-C)

This is the **current frozen baseline** of the agent, superseding the
Day 12 five-question run documented further below. All 90 questions were
executed against a real model (DeepSeek) on the `/agent/query` endpoint
and the run was frozen in November 2026.

### Retrieval and evidence collection

| Metric | Frozen value | Notes |
|---|---:|---|
| Evaluation questions | 90 | All executed |
| Questions containing anchor evidence | 63 | Others excluded from the recall denominator |
| Standard evidence anchors | 118 | Frozen question set |
| Anchors hit | 64 | Anchors found in the agent's final evidence |
| **Agent Evidence Recall (micro)** | **54.24%** | 64/118 |
| Agent Evidence Recall (macro) | 53.17% | Per-question then averaged |
| Questions with all anchors hit | 31.75% | Of the 63 questions with anchors |
| Mean evidence per question | 8.34 | Collector capacity is 10 |
| Questions reaching the 10-item cap | 51/90 | A full pool is not proof of sufficient quality |
| Questions hitting the tool-call limit | 72/90 | `limit_exceeded` observed in the snapshot |

Targets set for later phases are **77/118 = 65.25%** (phase one) and
**89/118 = 75.42%** (phase two). **These are engineering goals and have
not been measured as achieved.**

### Citation grounding

| Metric | Value |
|---|---:|
| Total citation claims | 764 |
| Locatable citations | 651 |
| Not locatable in evidence | 101 |
| Page mismatches | 12 |
| **Citation Validity** | **85.21%** |
| Citation Source Accuracy | 86.78% |
| Page Accuracy | 98.43% |

Citation Validity measures whether a parsed citation can be matched inside
the evidence pool. **It does not by itself prove that the quotation
semantically supports the claim.** Page verification allows a page-tolerance
margin, so Page Accuracy must not be read as exact page correctness.

### Answer behaviour and status

| Metric | Value | Notes |
|---|---:|---|
| `completed` | 8/90 | Agent finished normally |
| `forced_answer` | 38/90 | Finished after hitting the call limit |
| `partial_evidence` | 44/90 | Some citations failed grounding |
| Engineering failure | 0/90 | Does **not** imply absence of retrieval, citation or semantic issues |
| Automatic behaviour accuracy | 90.41% | Only over behaviour types decidable by current rules |
| Automatic refusal rate on unanswerable questions | 69.57% | Rule-based, not a substitute for human judgement |
| Automatic false-refusal rate on answerable questions | 0% | Rule-based |

### Human review

All 90 questions of M6-C received a full manual review.

| Review dimension | Supported / Pass | Not supported | Uncertain | N/A |
|---|---:|---:|---:|---:|
| Claim supported by evidence | 79 | 0 | 11 | 0 |
| Answer completeness | 6 | 4 | 57 | 23 |
| Refusal correctness | 30 | 0 | 0 | 60 |

Two cautions that must not be dropped:

1. On completeness, only **10** questions were judged clearly supported or
   unsupported (6 supported, 4 not); the other 57 were uncertain. "6/10"
   **cannot** be simplified into "60% of all answers are complete".
2. Human review and the automatic rules have **different denominators**;
   their percentages are not interchangeable.

Aggregate metrics and review counts are stored in
`evaluation/results/agent_quality_m6c_manifest.json`.

## Research agents and evidence guarantees

The single-turn agent exposes a whitelist of registered tools (`search_papers`, `search_chunks`, and `get_evidence`) through a bounded `ToolExecutor`. The database tool session uses a read-only transaction with a per-query statement timeout. Tool output is treated as untrusted input; IDs, page numbers, and quotations must be grounded in stored evidence rather than fabricated.

The separate multi-step LangGraph workflow supports cross-paper evidence gathering, structured extraction, exact quotation checks, evidence-matrix coverage assessment, and a bounded supplementary search round.

**Important distinction:** Exact quote matching only checks whether a proposed quotation appears in the retrieved source text. It **does not** establish that the quotation has been attributed correctly, that a claim is semantically supported, or that the final answer is accurate. PDF extraction can also have reading-order limitations, especially with multi-column papers.

### Day 12 research evaluation

> This five-question run is a historical milestone; the current frozen baseline is M6-C (90 questions).

A recorded evaluation used five cross-paper research questions over two database-stored papers:

| Recorded metric | Result |
|---|---:|
| Research questions | 5 |
| Tool calls | 21 |
| Verbatim quotations verified | 46 |
| Proposed quotations rejected | 8 |
| Exact quote substring-match rate | 85.2% |
| Reported model tokens | 57,074 |

These are **workflow and substring-grounding measurements**, not a validated answer-accuracy score. See [Day 12 Evaluation Report](docs/day12_report.md) for details and limitations. Real-model evaluation requires deliberately configured credentials, paper data, and an appropriate test budget.

## Testing and continuous integration

**Use the guarded test launcher rather than invoking pytest directly:**

```bash
python -m scripts.run_tests -q --tb=short
```

The launcher verifies a dedicated `docurag_test` PostgreSQL database before application/test initialization. Do not run integration tests against a development or production database. Local integration testing needs the correctly configured test database and supporting services.

The GitHub Actions workflow provisions PostgreSQL and Redis services, installs dependencies, checks syntax, runs Alembic migrations on a clean test database (including `pg_trgm` setup), and executes the suite with `LLM_PROVIDER=mock`. The latest local full-suite run (November 2026, with private local evaluation fixtures present) reported **985 passed, 6 failed, 6 warnings**. Some raw evaluation snapshots and source-text candidate fixtures are withheld from the public repository for privacy; tests that require them need separately authorized local copies and cannot be reproduced from the public checkout alone. These six existing failures reflect a conflict between Collector test expectations and the current conservative strategy; cross-document coverage remains an unresolved risk. They have not been deleted, skipped, or relaxed. **Current acceptance is BLOCKED.** The current changes have not been verified by a passing CI run.

## Retrieval quality evaluation

DocuRAG does **not** use vector or embedding-based retrieval. Retrieval is served by PostgreSQL literal substring matching, full-text search (`websearch_to_tsquery` against a GIN-indexed `tsvector`), and Reciprocal Rank Fusion over both paths.

This is a deliberate choice rather than a missing feature. The evaluated query set is terminology-shaped ("Log-Mel spectrograms", "temperature scaling", "AUC"), a workload where exact term matching already reaches full evidence recall. An embedding pathway would add indexing cost, storage, and query latency without measurable gain on this workload. The trade-off is that **semantic or paraphrased queries are out of scope**, and this is stated rather than implied.

### Measured results (Day 10)

Corpus: 2 parsed English papers (documents 31 and 32). Task: 15 keyword evidence-location questions. Two chunking configurations (300/50 and 500/50), top-K = 5. Raw per-question JSON with SHA-256 integrity checks lives in `evaluation/results/`.

| Chunk | Strategy | Recall@5 | Hit@5 | MRR@5 | Mean latency (ms) |
|---|---|---:|---:|---:|---:|
| 300/50 | literal | 0.9333 | 0.9333 | 0.8667 | 9.54 |
| 300/50 | fts | 0.8667 | 0.8667 | 0.6500 | 7.18 |
| 300/50 | hybrid | 0.9333 | 0.9333 | 0.8500 | 6.93 |
| 500/50 | literal | 1.0000 | 1.0000 | 0.9667 | 8.82 |
| 500/50 | fts | 0.9333 | 0.9333 | 0.6722 | 3.73 |
| 500/50 | hybrid | 1.0000 | 1.0000 | 0.9333 | 4.06 |

Metrics are computed by `app/evaluation/metrics.py`. `evidence_recall_at_k` is the fraction of gold evidence character spans fully covered by a retrieved chunk; `hit_at_k` requires every span of a question to be covered; `mrr_at_k` is the reciprocal of the rank at which coverage completes. Latency covers PostgreSQL retrieval calls and Python fusion only, excluding file I/O.

### How to read these numbers

- Literal matching ranks best on this question set. Hybrid RRF improves evidence coverage over FTS alone, but does not beat literal on ranking position.
- Full-text search trails literal mainly because the index uses the `simple` text search configuration, which performs no stemming — "models" does not match "model", "datasets" does not match "dataset". Migrating to the `english` configuration is a tracked follow-up.
- **This benchmark is small and saturated.** 15 questions over 2 papers, all keyword-style, is not sufficient evidence of retrieval quality. Recall@5 of 1.0000 means the set is too easy to discriminate between strategies, not that retrieval is solved. Expanding the question set and corpus is required before these numbers should be quoted as a quality claim.

See [Day 10 retrieval report](evaluation/results/README_day10.md) for per-question rank differences and the full limitations list.

## Day 13 Docker demonstration (synthetic data)

An end-to-end engineering demonstration used a **synthetic, unpublished PDF**. Observed results:

| Check | Observed result |
|---|---|
| Async PDF submission | HTTP 202 |
| Celery job | `completed` on first attempt |
| Parsed chunks | 3, with page references |
| Literal search | HTTP 200; one hit from `postgres_literal` |
| Evidence location | Demo document 1 / chunk 1 / page 1 |
| Default HTTP Mock agent | HTTP 200; one Mock LLM call, zero tools |
| Scripted-Mock → real PostgreSQL tool | Two Mock responses, one successful `search_chunks` call |
| HTTP observability | Request ID returned and recorded in Docker JSON log |

The scripted demo lives at `evaluation/demo/run_agent_tool_demo.py`. **It assumes the Docker database already contains the synthetic demonstration document as ID 1 and the expected matching chunk as ID 1.** It is not yet a portable, fresh-install, one-command demo. With the expected data present, run it in the API container using:

```bash
docker compose --env-file .env.docker exec -T api \
  python - < evaluation/demo/run_agent_tool_demo.py
```

The synthetic PDF can be regenerated for testing; it is not an authentic scientific publication. The fixed scripted answer should not be interpreted as an independently generated or verified model conclusion.

## Security and operational limitations

- The supplied deployment binds the API to localhost and does not expose PostgreSQL or Redis ports on the host.
- `AUTH_ENABLED=true` is the intended deployment configuration. A single shared API key is **not** a multi-user identity, role, or document-ownership system; anyone with that key may access the instance's protected resources.
- Credentials belong in ignored local environment files, never version control. API keys are not embedded in this README.
- The original PDF storage must remain accessible to both the API and worker; the Compose stack shares a named upload volume.
- The database and uploaded files persist in named volumes. Backups, key rotation, rate limiting, and production deployment controls still require operational planning.
- No OCR is provided for image-only PDFs. Extracted text order and attribution need review for complex layouts.
- PostgreSQL literal/FTS search is distinct from semantic vector retrieval; embedding-based search has not been verified or delivered.
- Agent tools and exact quotes improve traceability, but do not guarantee sound research conclusions. Human verification is still needed for high-stakes or publishable findings.

## What is not measured yet

The following metrics currently have **no reliable data** and must not be
reported as achieved:

- Agent Evidence Recall and Citation Validity of the **current** code on the
  full 90-question set.
- Paired gains of the current code against a no-fallback control group under
  the same corpus and model.
- Human-reviewed fact support, irrelevant-evidence ratio, `must_not`
  violations, and answer completeness for new answers.
- Token, cost and end-to-end P95 figures for a new real-model run.
- Human-review quality of the 30-candidate set: the templates are still
  `unreviewed / not_evaluated`.
- Acceptable thresholds for P95, tokens and cost in a formal A/B: the
  same-environment baseline variance must be measured first.

Current acceptance status: **BLOCKED**, pending the phase-one paired
experiment.

## Further documentation

- [M6-C baseline summary](evaluation/results/README_m6c.md)
- [M6-C frozen aggregate manifest](evaluation/results/agent_quality_m6c_manifest.json)
- [Phase 1 experiment plan](docs/p1-1-phase1-paired-experiment.md)
- [Candidate Trace acceptance](docs/p1-1-candidate-trace-acceptance.md)
- [Day 10 retrieval report](evaluation/results/README_day10.md)
- [Day 12 evaluation report](docs/day12_report.md)
- [Upgrade roadmap (Day 14 – Day 27)](docs/upgrade-plan.md)
- [Development log](docs/development-log.md)
- Interactive API reference: <http://127.0.0.1:8000/docs> (when running locally)

## Development status

DocuRAG is an engineering and research-learning project. Its deployment, ingestion, bounded tool-chain, database retrieval, and CI have been exercised. Vector retrieval is intentionally out of scope rather than pending; semantic answer quality, OCR, and per-user authorization remain areas for future work.
