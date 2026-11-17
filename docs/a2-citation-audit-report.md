# A2：回答引用核验（后端不信模型）

## 问题

`status="completed"` 过去只表示"模型这一轮跑完了"，不表示"回答可信"。

`collect_evidence()` 确实只从成功的工具结果构造证据，所以模型编造的
`document 999999 / chunk 888888 / page 42` **进不了 `evidence` 列表**
（`tests/test_agent_api.py` 早已锁住这点）。但更关键的缺口没人管：

那段伪造文本会**原样返回给调用方，而且 `status` 仍是 `completed`**。
调用方拿到一个"成功"的响应，无从判断回答里的引用是否真实存在。
约束只写在 `SYSTEM_PROMPT` 的一句 "Never invent document IDs" 里，而提示词不是校验。

## 改动

| 文件 | 改动 |
|---|---|
| `app/agent/answer_citations.py` | 新增。纯函数层：`extract_citation_claims` / `audit_answer_citations` / `citation_warning` |
| `app/api/agent.py` | `/agent/query` 返回前核验回答正文；只降级不改写；写结构化核验日志 |
| `app/schemas/agent.py` | `status` 增加 `partial_evidence`；新增 `citation_audit` 字段 |
| `app/agent/research_agent.py` | `AgentResult.status` 同步该字面量（词汇表一致，Agent 本身不会产生） |
| `app/agent/research_planner.py` | `DOCUMENT_PATTERN` 额外接受 `document_id=31` 写法 |
| `tests/test_agent_answer_citations.py` | 新增，15 个用例（纯函数层） |
| `tests/test_agent_api.py` | 更新 1 例 + 新增 3 例（HTTP 层） |
| `tests/test_research_planner.py` | 新增 1 例，锁住共用正则的下划线写法 |

零模型调用、零数据库查询：核验只对 `answer` 字符串和已收集的 `evidence` 做比对。

## 关键设计决策

**1. 一处引用 = 一组相邻片段，而不是一个 token**

`"According to document 31, chunk 5, page 3"` 是一条声明，不是三条。
分组规则：片段间隔 ≤ 60 字符，且它们之间不出现 `.!?。！？;；换行`。

第二个条件是为了避免把两句话的页码拼到一起：
`"document 31 is strong. Page 12 has details."` 会被拆成
`(document 31)` 和 `(page 12)` 两条声明，后者按"仅页码"单独核验。
这条规则偏保守——宁可多报一条可疑引用，也不要把伪造页码藏进上一个文档名下。

**2. 页码容差默认 1 页**

模型的 "第 3 页" 常常是近似表述。证据区间 4–5 且声明第 6 页时不报警，
声明第 9 页计入 `page_mismatched`。容差可配置，`page_tolerant=0` 即严格模式。

**3. 只降级，不升级**

核验只可能把 `completed` 改成 `partial_evidence`，绝不会把任何失败状态改成成功。

**4. 只追加，不改写**

原回答一字不动，仅在末尾追加
`\n\n⚠ 本回答含 N 处无法在检索证据中定位的引用，请勿直接采信。`
这样 diff 和审计都还能对齐到模型原文。

**5. 同一条声明重复写多次只算一次**

否则模型复读同一句会把 `total_claims` 和告警数量一起放大。

## 离线验证结果

本机 Python 没有 pydantic/fastapi，用最小替身注入 `sys.modules` 后
直接 import 仓库里的 `answer_citations`，跑了 24 项断言，全部通过：
伪造三段引用合并为 1 条且判不可定位、双文档各自命中、页码区间/容差/超差、
中文 `第 3-4 页`、`document_id=31`、空 evidence、无引用、跨句拆分、去重、
`第31章` 不算页码、以及规划器共用正则的三种写法。

## 顺带发现的两个问题

**1. 正则回溯把 `第31章` 截成 `第3`**

初版 `PAGE_PATTERN` 在 `第31章` 上匹配成功——`(\d+)` 回溯成 `3`，
尾部否定断言看到的是 `1` 而不是 `章`。加 `(?![0-9])` 后修好，
这条已经写进离线断言与 pytest 用例。

**2. 结构化日志在生产环境原本不会输出**

`Dockerfile` 用 `uvicorn app.main:app` 启动，uvicorn 默认配置只设置自己的 logger，
**root 仍是 WARNING**。因此 `logger.info` 打在 `docurag.agent.*` 这类自有命名空间上
会被整条丢弃——这同样影响已有的 `docurag.agent.tools` 审计日志。

A2 按 `app/core/request_logging.py` 的既有做法，给 `docurag.agent.citations`
显式挂了 `StreamHandler`。`docurag.agent.tools` 仍未修，留到 A5（重试与成本落库）
一起统一处理，避免在这一步同时改全局日志配置。

## 局限（写清楚，别夸大）

- 只识别**正文里显式写出**的 document / chunk / page。模型若用"该论文""图中所示"
  这类指代，核验不会产生任何 claim，也就不会告警——此时 `has_any_citation=False`，
  调用方应理解为"没有可核验的引用"，而不是"引用已被验证"。
- 只做**存在性**核验：证据里有这个 chunk、页码对得上。**不**校验"引用的这句话是否
  真的出现在那段原文里"——那需要逐字对齐，属于 `fact_grounding.py` 在 Graph 侧的职责。
- 页码容差是启发式。1 页的容差放过近似表述，也意味着错 1 页的伪造不会被抓。
- 尚未覆盖 `docs/agent-upgrade-taskbook.md` 里 A2 之外的场景：多轮、流式、拒答。
