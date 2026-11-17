# P0-3：动态 ID 与可复现工程演示

## 验证边界

本阶段不修改 Agent 协议、Graph 终态、Planner、模型或数据库结构。

| 验证层次 | 本阶段的执行方式 | 不能由此推断的结论 |
| --- | --- | --- |
| 合成数据工程冒烟 | 生成 PDF，实际 API 上传，真实 PostgreSQL/Redis/Celery Worker | 真实论文科研语义质量 |
| Mock Agent 工具验证 | 脚本化 MockLLMAdapter，真实只读数据库工具 | 真实 Provider 的模型决策能力 |
| 真实论文科研评估 | 精确文件名解析语料 ID，人工语义审核表保留 | 引用匹配成功不等于结论正确 |
| 真实 Provider 调用 | 本阶段未调用；真实评估需显式启用付费开关 | 不把历史 P0-1 冒烟算作此次调用 |

FastAPI 路由通过 TestClient 在演示子进程内执行，不启动独立 HTTP 服务器。
Celery Worker 是另一个真实进程，不使用 eager 模式；集成测试中的派发替身则明确不算真实 Worker。

## 免费演示

在 WSL/Linux 项目根目录执行，使用现有虚拟环境；无需开发 API 或已有论文：

```bash
source .venv/bin/activate
python -m scripts.smoke_dynamic_demo --runs 2 --timeout 30
```

前提：PostgreSQL、Redis 可用，数据库已经应用现有 Alembic 迁移，`.env.test` 或环境变量
`TEST_DATABASE_URL` 指向专用 `docurag_test`。凭据留在本机配置中，不复制进命令或报告。
脚本不会创建、重置数据库或自动运行迁移；缺表时明确失败。
Redis 地址优先来自环境变量，其次 `.env.test`，最后 localhost:6379/0。

脚本会在任何上传之前检查数据库 URL 和 `current_database()`，并探测 Redis。
随后启动仅消费 `docurag-smoke-<UUID>` 的 Worker，等待其注册专用队列。
启动上限 20 秒，每轮任务等待由 `--timeout` 控制，子进程另有整体超时。
Worker/API 子进程设置数据库连接、语句和锁等待超时；无可用 Worker 时不上传。
CI 增加了同一命令，设置 3 分钟步骤超时，使用既有隔离 PostgreSQL/Redis 服务，无付费凭据。
本机执行通过不等于 GitHub Actions 的新增步骤已远程执行。

## 动态标识流转

1. `synthetic_pdf()` 沿用测试中的 PyMuPDF 构造方式，将本轮 UUID 写入原文。
2. `POST /papers/upload` 返回数据库生成的 `document_id`、`task_id`。
3. `wait_for_task()` 查询真实数据库任务状态，等待 Worker 提交页面与 Chunk。
4. `POST /search` 使用本轮 UUID 和实际 `document_id` 做 PostgreSQL 字面检索。
5. 检索命中中的 `chunk_id` 传入 Mock Agent 的 `get_evidence` 工具参数。
6. 核对工具结果、检索结果、页面、Chunk 的文档 ID、Chunk ID、页码和内容；下载原 PDF 比较字节。
7. 只有验证和清理均完成后，CLI 才输出 `passed: true`。

没有任何步骤要求主键从 1 开始，也不会重置数据库序列。

## 数据生命周期与失败恢复

- 每轮文件名为 `docurag-smoke-<UUID>.pdf`，数据库主键由上传响应取得。
- 删除前重新验证测试库身份，并核对该 ID 的文件名属于本轮。
- 使用既有 `DocumentDeletionService` 删除本轮文档，级联删除页面、Chunk、处理任务。
- 活跃任务不强制删除；超时/派发失败时返回非零并输出本轮定位信息。
- 只领取本轮 `file_id` 对应的清理任务，沿用现有租约及执行编号，不调用全局清理扫描。
- 文件删除失败时释放清理租约，保留 pending 清理任务，输出 `file_id` 与恢复目录。
- 成功后保留 completed 文件清理记录作为预期审计数据，不删除历史记录。
- 启动器停止自己创建的 Worker；成功时删除自己的 Redis 队列和临时目录。
- 失败时保留专用队列和临时目录，避免丢失仍在排队的任务或未删文件，不能称为“清理成功”。

文件删除失败但文档已删除时，可在确认输出的 `file_id` 和 `recovery_directory` 属于本轮后，
使用 `cleanup_file_job(db, file_id, LocalFileStorage(Path(recovery_directory)))` 恢复单个清理任务。
调用前应先配置 `DATABASE_URL` 为同一专用测试库；该函数还会再次验证服务器实际数据库名。
不要用开发 Worker/Beat 扫描来替代这一步，它们可能使用不同的上传目录。
pending/processing 任务则先核对任务状态并按现有恢复流程处理，不能绕过活跃任务保护直接删除。
操作系统强杀、断电等不能由 Python finally 保证清理，需要上述定位信息进行恢复。

## 真实论文评估

真实论文仍由用户显式准备，不自动上传私有论文，也不把合成语料混入科研评估。
按数据库中完整、精确的文件名指定两篇语料，顺序对应问题中的第一、第二篇：

```bash
python -m scripts.evaluate_day12_real \
  --papers 'first-paper.pdf' 'second-paper.pdf' --check-corpus
```

此命令只读数据库，不调用模型。零候选、多候选、重复标识、未完成解析均拒绝继续，
不会静默挑选最大 ID、第一条记录或猜测原来的 31/32。
文件名存在歧义时应先人工确认语料，而不是自动改名或删除其他文档。
预检输出包含内容 hash，便于核对实际论文；标识当前采用精确文件名，不是 DOI 模糊搜索。

以下命令可能消耗 DeepSeek 额度，只有明确同意后才执行：

```bash
python -m scripts.evaluate_day12_real \
  --papers 'first-paper.pdf' 'second-paper.pdf' \
  --all --enable-paid-call
```

未指定输出目录时使用微秒时间戳；指定 `--output-dir` 时要求目录不存在。
历史报告、JSON、人工审核 CSV 不覆盖、不重写。真实科研语义仍需人工审核，未新增语义质量指标。

## 实际验收

本次针对性测试命令：

```bash
python -m scripts.run_tests tests/test_demo_dynamic_ids.py -q --tb=short
python -m scripts.run_tests -q --tb=short
```

针对性 18 通过；全量 526 通过、0 失败，6 条既有依赖弃用警告。

| 场景 | 实际结果与证据层次 |
| --- | --- |
| 无文档测试库首次运行 | 本机真实 Worker 冒烟通过；不是重新创建 schema 或容器初始化验证 |
| 非空测试库首次运行 | 创建本轮独立哨兵文档后，真实 Worker 冒烟通过，哨兵保持不变 |
| 同一测试库连续运行两次 | 真实 Worker 两轮通过；数据库集成测试也覆盖 |
| ID 不从 1 开始 | 真实运行曾生成 document 14592/14593、chunk 7671/7672；非空库再生成 14625/14626 |
| Worker 处理失败 | 数据库 failed 状态与派发替身测试通过；未声称真实 Worker 故障注入 |
| 查询为空 | 真实数据库/API + 检索空结果替身，明确失败并清理，测试通过 |
| 文档标识重复或缺失 | 真实 PostgreSQL 消歧测试通过，另覆盖未解析文档 |
| 清理异常 | 存储异常注入后非成功、任务可重试、恢复后文件消失，测试通过 |
| 原始页面不一致 | 页面响应异常注入后校验失败，测试通过 |
| 数据库身份、超时、历史保护 | 拒绝非测试库/服务器身份错配、等待有界、历史输出不覆盖，测试通过 |

真实 Worker 验证后文档数量回到 0，页面、Chunk、处理任务均清空本轮数据；
只留下预期的 completed 文件清理审计记录。哨兵文档由验证脚本仅按自身 ID 与 UUID 文件名删除。

当前 WSL 中 `docker` 不可用，未验证 Docker Compose、镜像构建及从全新容器初始化的完整链路。
现有 Compose 无需本次修改；Dockerfile 当前也未复制演示/评估脚本，不应宣称可直接在现有镜像中运行新入口。
本阶段没有真实 Provider 调用，也没有执行真实论文付费评估。

## 后续边界

下一步优先在 Docker 可用环境执行隔离容器验收，其次验证新增 CI 步骤，再准备公开论文语料及人工语义基准。
这些任务本阶段不继续实施。
