# A4：让研究流上线（`POST /agent/research`）

## 问题

`build_research_graph` 是项目里技术含量最高的部分——逐字引文核验、证据矩阵、
覆盖率判断、补检、拒答——但它只被 `tests/*` 和 `scripts/evaluate_day12_real.py`
调用，**没有任何 HTTP 路由**。线上唯一可用的 `/agent/query` 走的是模型自主
工具循环，返回模型原文，后端只做引用存在性核验。

也就是说：README 里"source-aware"的可信度来源，调用方根本摸不到。

## 改动

| 文件 | 内容 |
|---|---|
| `app/api/agent_research.py`（新） | `POST /agent/research`，装配 Graph、映射异常、写审计日志 |
| `app/schemas/agent_research.py`（新） | 请求/响应模型，含 `degraded_reason` |
| `app/main.py` | 把新 router 加进鉴权 tuple |
| `tests/test_agent_research_api.py`（新） | 9 例 |

请求：

```json
{ "question": "Compare the detection methods in document 31 and document 32." }
```

响应：

```json
{
  "status": "partial_evidence",
  "answer": "……",
  "tool_calls": 2,
  "evidence_matrix": [ { "document_id": 31, "quote_verified_facts": [] }, … ],
  "evidence_judgement": { "sufficient_quote_coverage": false, "missing_fields": {…} },
  "steps": [ { "step": "plan", "status": "success", "detail": "…" }, … ],
  "usage": { "input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "latency_ms": 0.0 },
  "degraded_reason": "mock_provider_no_fact_extraction"
}
```

## 三个必须处理的坑

### 1. 默认配置（mock）下接口会 100% 失败

`LLM_PROVIDER=mock` 时 `get_llm_adapter()` 返回的 `MockLLMAdapter` 输出的是自然
语言（"Mock LLM is configured..."），而 `FactExtractor` 要 `json.loads` + 严格
schema 校验 → 必抛 `FactExtractionError`。节点会捕获它，但结果是"每个请求都
没有事实"，而 mock 正是 README 让人照抄的配置。

处理：`get_fact_extractor()` 在 provider 为 mock 时返回 `None`，
`build_research_graph(executor, None)` 就不注册 `extract_facts` 节点，
响应标注 `degraded_reason="mock_provider_no_fact_extraction"`，
并在 `answer` 末尾追加说明：

> 注意：当前 LLM_PROVIDER=mock，本次未执行事实抽取，因此不存在任何通过
> 引文核验的研究陈述。证据矩阵中所有字段状态均为 not_searched/insufficient，
> 只能作为候选检索结果，不能作为研究结论。

**没有**降级成"假装成功"：`status` 仍是 `partial_evidence` 而不是
`quote_verified`，`quote_verified_facts` 全为空，`usage.total_tokens` 为 0。

### 2. 规划失败返回 422，不是 200

A1 之后规划失败不再抛异常，而是以 `status="planning_failed"` 走完流程并给出
可读回答。但 A4 的契约要求"规划失败是客户端错误"。两者冲突时选择：

- HTTP 状态给 **422**（问题无法转成检索计划，属于调用方输入问题）；
- 把那段可读回答放进 **`detail.answer`**，前端仍能原样展示。

```json
{ "detail": { "error": "planning_failed", "detail": "At least two explicit document IDs are required",
              "answer": "无法为该问题生成可靠的检索计划……", "request_id": "..." } }
```

`except ResearchPlanningError` 分支仍然保留——它是防御性的：万一以后有人绕过
`plan_node` 直接调用规划器，也必须是 422 而不是 500。

### 3. 纯空白问题会变成 500

`initial_research_state()` 对空白问题抛 `ValueError`，那会落进路由的
`except Exception` → 500。所以在 `AgentResearchRequest` 里加了
`field_validator` 直接拒绝（`min_length=1` 拦不住 `"   "`）。
客户端输入错误不该由服务端 500 表达。

## 其他取舍

- **`thread_id` 接收但不使用。** 没有 checkpointer，传了也不会记住上下文。
  现在接收是为了固定客户端契约；真正启用要等 A6。schema 的 docstring 里写清了。
- **Graph 按请求新建。** `ToolExecutor` 带 `call_count` 与 `_seen_call_ids`，
  跨请求复用会让第二个请求直接撞 `duplicate_call_id`。开销可接受，正确性优先。
- **`usage` 只统计事实抽取。** `/agent/research` 不跑模型自主工具循环，
  没有工具调用产生的 token。
- **日志只记元数据。** `event=agent_research` 带 `status` / `tool_calls` /
  `evidence_count` / `matrix_rows` / `degraded_reason` / `request_id`，
  不写问题正文与证据原文。另外给这个 logger 显式挂了 handler——uvicorn 下
  root 停在 WARNING，不挂就整条丢弃（与 A2 同一个坑）。

## 验收

| 编号 | 内容 | 结果 |
|---|---|---|
| V1 | 正常路径返回两行矩阵 + 完整步骤链 | 通过 |
| V2 | mock 配置下 200，`degraded_reason` 非空 | 通过（首轮因文案措辞失败，已统一） |
| V3 | 无 `X-API-Key` → 401 | 通过（证明 router 已入鉴权 tuple） |
| V4 | planning 失败 → 422 | 通过 |
| V5 | 全量 ≥ N0 | **565 passed**（556 + 9，N0=526） |

## 测试修正（首轮 564 passed / 1 failed）

`test_research_degrades_under_mock_provider` 挂在
`assert "未执行事实抽取" in body["answer"]`。

- **不是逻辑错误**：同一用例上一行 `body["degraded_reason"] ==
  "mock_provider_no_fact_extraction"` 已通过，说明降级分支确实执行了。
- **根因是文案不一致**：`MOCK_DEGRADED_NOTE` 写的是"本次**没有**执行事实抽取"，
  而测试与任务书 A4-T3 都写"**未**执行事实抽取"。
- **处理**：把常量改为"本次未执行事实抽取"，与本文件引用一并统一到任务书措辞。
  断言没有放宽，也没有改成比对常量自身（那样测不到用户可见文案）。

教训：面向用户的固定文案属于契约，测试用 `in` 断言它时，
文案常量与文档必须逐字对齐，否则会为纯措辞差异白跑一轮全量测试。

## 局限

- **仍无多轮**：`thread_id` 只做校验；`graph.compile()` 没有 checkpointer。
- **同步阻塞**：一次请求串行跑完检索、抽取、补检，长问题可能几十秒，
  前端需要 SSE（Day 17 的事）。
- **无 token 硬预算**：事实抽取的用量只统计不限制，A5 才做。
- **`/agent/query` 未改**：两接口并存是刻意的，便于对比"模型自主"与"流程受控"，
  但也意味着两套引文核验语义并存（A2 的存在性核验 vs 本接口的逐字核验）。
