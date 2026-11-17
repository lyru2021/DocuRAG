# 最近做了什么 —— DocuRAG（2026-10-08 ~ 2026-10-28）

## 一句话定位

我在做一个叫 **DocuRAG** 的后端 + Agent 项目：把学术论文 PDF 灌进 PostgreSQL，做成**可溯源（每一句话都能指回文档 / Chunk / 页码）的证据检索系统**，再在其上搭一个**受控的多步科研 Agent**，让它跨论文找证据、核验原文引用、产出可审计报告。

技术栈：Python 3.11 / FastAPI / PostgreSQL（SQLAlchemy + Alembic）/ Redis + Celery / LangGraph / PyMuPDF / pytest + GitHub Actions。

**一个刻意的设计取舍**：项目不做 embedding 向量检索。评测的查询全是术语型的（"Log-Mel spectrograms""temperature scaling"），PostgreSQL 的字面匹配 + 全文检索已经跑满 Recall@5 = 1.0，加向量只会多出索引成本和延迟而没有收益。这是测得出来的判断，不是偷懒。

---

## 主线进度（已提交，10-08 ~ 10-21）

| 阶段 | 做了什么 |
|---|---|
| Day 1–4 | FastAPI 骨架、PostgreSQL 持久化、事务隔离与 SAVEPOINT 回滚测试、独立测试库 `docurag_test` |
| Day 5–6 | PDF/TXT 上传（PyMuPDF 解析、10 MiB 限制、SHA-256）、字符偏移分块（300/500 + 50 重叠）、`document_pages` 页映射与跨页 Chunk |
| Day 7–9 | 论文元数据表、可溯源证据 API、PostgreSQL 字面检索 + FTS（`pg_trgm`） |
| Day 10 | 检索评测：15 道题 / 2 篇论文，跑出 literal / fts / hybrid 消融表，最高 Recall@5 = 1.0、MRR@5 = 0.9667，平均延迟 4–10 ms |
| Day 12 | LangGraph 多步科研流水线 + DeepSeek 真实调用评测：5 道跨论文题、21 次工具调用、46/54 条引用通过精确匹配（85.2%）、57,074 tokens |
| Day 13 | Docker Compose 六服务编排、GitHub Actions CI（干净 PostgreSQL/Redis + 迁移 + 全量测试）、`X-Request-ID` 链路日志、一鍵演示脚本 |

---

## 最近这一周我在攻的东西（10-27 ~ 10-28，尚未提交）

Day 13 之后我回头做了一轮**代码体检**，发现三个会"在面试里被戳穿"的硬伤，集中整改掉了三项 P0：

### P0-1：Responses 工具调用协议闭环

**问题**：旧实现把模型返回的工具调用 `json.dumps` 成一段 assistant 文本塞回历史，下一轮再由适配器靠"猜 JSON 形状"还原成 function_call。推理项（reasoning）、调用 ID、原始参数串全在这一来一回里丢掉了；更糟的是，**普通回答如果恰好长得像那个 JSON，也会被误判成工具调用**。

**改法**：引入 `ProviderState`，在 `LLMResponse` / `LLMMessage` 里携带 Provider 原生输出项，`LLMMessage.tool_calls` 显式表达调用意图，工具执行后按 `call_id` 生成 `role=tool` 消息，适配器显式回放完整历史（`system → user → reasoning → function_call A/B → function_call_output A/B`）。同时兼容 OpenAI（保留加密 reasoning）和 DeepSeek（无状态，不发送 `store` / `include`）两家协议边界。

**收益**：模型的多轮工具调用不再靠文本猜测 `call_id` 能正确配对成功/失败结果；也补了 httpx MockTransport + 真实 OpenAI SDK 序列化层的结构断言测试（27 个参数化用例）。**用旧代码跑这批新测试：12 失败、2 通过**——正好证明它是真 bug 而不是我补测试的错觉。

### P0-2：科研 Graph 的最终回答终于说实话了

**问题**：`answer_node()` 压根不读证据矩阵，不管前面检索、核验跑得多好，永远返回 `insufficient_evidence` + "未找到充分证据"。等于整条流水线的产出被最后一步吞了。

**改法**：重写 `answer_node()`，改为以最终证据矩阵的 `quote_verified_facts` 为准生成确定性报告，新增 `partial_evidence` / `quote_verified` 两个终态；对同一 `(document_id, chunk_id)` 出现正文或页码冲突的来源，剔除并给出明确警告。

**我在文档里钉死的一条边界**：引文精确匹配只证明"这句话确实出自这里"，**不等于这句话支持了模型的论断**。所以报告仍然标注"引用已核验，陈述待审核"，不会把字段状态偷偷升级成 `supported`。

### P0-3：把硬编码 ID 的演示换成真能复现的工程验证

**问题**：原来的演示脚本假设数据库里"文档 ID 一定是 1、Chunk ID 一定是 1"，换个环境就废，而且这在面试官眼里等于承认"只在脏数据上跑通过"。

**改法**：写 `scripts/smoke_dynamic_demo.py`——每轮生成带 UUID 的合成 PDF，真实调上传 API 拿到数据库生成的 `document_id`，起一个独立的真实 Celery Worker（非 eager 模式）消费专用队列，再用本轮 UUID 做真实 PostgreSQL 检索，把命中的 `chunk_id` 传进 Mock Agent 的 `get_evidence`，最后逐级核对文档 ID / Chunk ID / 页码 / 原文，并下载原 PDF 比对字节，结束后义务清理本轮数据。

**最有说服力的一个细节**：真实跑下来出现过 `document 14592/14593`、`chunk 7671/7672`，非空库再跑一轮是 `14625/14626`——**整个流程真的不依赖主键从 1 开始**。

顺带把 Day 12 的真实评测脚本改成按**精确文件名**定位语料：零候选、多候选、重复标识、未解析文档一律拒绝继续，绝不"静默挑最大的 ID"或猜回 31/32。清理失败也留了 `file_id` + `recovery_directory` 的可恢复路径。CI 里加了同一条真实 Worker 冒烟步骤。

### 测试数字的增长

466（Day 13 基线）→ **493**（P0-1）→ **508**（P0-2）→ **526**（P0-3），全程 0 失败。

---

## 今天（10-28）在做的

按 `docs/upgrade-plan.md` 今天的计划是 Day 15（FTS 词干化 `simple` → `english`，因为现在 "models" 匹配不到 "model"，这是 FTS 通路 MRR@5 只有 0.6722 的主因）。实际我把时间花在了 P0-1/P0-2 的收尾上——给 `ToolRegistry`、`ToolExecutor`、`ResearchAgent` 补解释性注释、清理格式，**这几处改动还没跑全量回归，也没提交**。Day 15 顺延。

---

## 我没做的事（诚实边界）

这几条我会在任何场合主动说，因为它们是这个项目的可信度来源：

- **没调用过真实付费模型做 P0-1 冒烟**：脚本支持 `--enable-paid-call`，需要显式同意和 API Key，本次没跑。协议结构测试通过 ≠ 真实 Provider 已验收。
- **没验证 Docker Compose 链路**：当前 WSL 里 `docker` 不可用，Compose 编排、镜像构建、从全新容器初始化都没重跑过。
- **CI 新增步骤没远程执行过**：本机跑通不等于 GitHub Actions 上的新步骤已验证。
- **没重跑真实论文的付费评测**：Day 12 的 85.2% 是引用精确匹配率，不是答案准确率。
- 尚未做：OCR、多租户权限、向量检索（刻意不做）、语义正确性独立验证。
- Day 10 的 benchmark 只有 15 题 2 篇论文，**已经饱和**，Recall@5 = 1.0 说明题太简单而不是检索已解决——我不会把这个数字当质量声明写出去。

---

## 下一步

Day 15 起：FTS 词干化（预计能把 FTS 的 MRR@5 从 0.6722 拉起来，这是整个路线图里唯一能写进简历的"优化前 X → 优化后 Y"）；Day 16 把评测集扩到 50+ 题 / 8-10 篇论文，解掉评测脚本的三处硬编码；之后是 SSE 流式输出、LangGraph 持久化与多轮、LLM 调用韧性、Prompt injection 防护、多租户行级隔离。

---

## 附：简历 bullet 版（每条带数字和取舍）

1. **面向 PDF 论文的可溯源 RAG 后端**：FastAPI + PostgreSQL + Redis/Celery 异步解析流水线，page-linked 文本提取与字符偏移 Chunk 映射，每条证据可定位到 `document_id / chunk_id / 页码 / 原文子串`；466 项自动化测试 + CI 干净环境迁移校验。
2. **检索策略量化选型**：在自建标注集上跑 literal / FTS / RRF-hybrid 消融，得出"术语型查询下向量检索无增益"的结论并**据此主动放弃 embedding 方案**，避免无效索引与延迟开销；平均查询延迟 4–10 ms。
3. **受控多步科研 Agent**：LangGraph 编排跨论文检索→结构化事实抽取→引用精确核验→覆盖度判定→有界补充检索（单次 ≤5 次工具调用、≤1 轮补充），只读事务 + 语句级超时 + 调用预算；5 道真实跨论文题、21 次工具调用，引用核验通过率 85.2%（明确区分"引用匹配"与"语义正确"）。
4. **修复 Provider 工具调用协议缺陷**：原实现经 JSON 文本往返丢失 reasoning 与 call_id，改为 `ProviderState` 原生状态显式回放，兼容 OpenAI / DeepSeek 双协议边界，新增 27 个参数化协议用例。
5. **可复现性工程化**：把依赖硬编码主键的演示改造为动态 ID + 真实 Worker 全链路冒烟（实测在 document 14592+ 等非 1 起始主键下通过），含失败可恢复清理，并纳入 CI。
