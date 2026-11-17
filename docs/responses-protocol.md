# P0-1：Responses 工具调用协议闭环

本次范围是 Provider 状态传递、工具历史和相关协议验证。
不修改 Graph 回答节点、Planner、数据库结构、工具权限或调用预算。

## 根因与消息流

旧流程：

```text
Provider output: reasoning + function_call
  -> LLMResponse 仅保留解析后的 ToolCall
  -> ResearchAgent 将 ToolCall 列表写成 assistant JSON 文本
  -> Adapter 猜测 JSON 形状，再重建 function_call
  -> function_call_output
```

reasoning、调用项 ID 和原始 arguments 字符串在此过程中丢失。
更严重的是，普通 assistant 回答恰好具有同样的 JSON 形状时，也会被误判。

新流程：

```text
Provider output: [reasoning, function_call A, function_call B]
  -> LLMResponse(tool_calls=[A, B], provider_state=ProviderState(...))
  -> LLMMessage(role=assistant, tool_calls=[A, B], provider_state=...)
  -> ToolExecutor 执行 A/B，分别生成 role=tool、tool_call_id=A/B 的消息
  -> Adapter 显式回放：
     [system, user, reasoning, function_call A, function_call B,
      function_call_output A, function_call_output B]
  -> 下一轮继续追加原生输出和工具结果，直到最终答案或预算终止
```

## 代码职责

- `app/agent/llm_adapter.py`：新增 `ProviderState`，在 `LLMResponse` 和
  `LLMMessage` 中携带原生输出；`LLMMessage.tool_calls` 显式表达工具请求。
- `app/agent/research_agent.py:ResearchAgent.run()`：把状态放入本次请求的
  局部历史中，不把工具调用写成 JSON 文本。
- `app/agent/openai_adapter.py:generate()`：保留 SDK 输出项顺序及扩展字段，
  将缺失必要字段转换为 `LLMProtocolError`。
- `OpenAIAdapter._convert_messages()`：原生状态按所属 Provider 回放；
  无原生状态的 Mock 历史从显式 `tool_calls` 构建调用；普通文本始终作为文本。
- `ToolRegistry`、`ToolExecutor`、工具参数模型维持原有行为与安全限制。

`provider_state` 在消息和响应上使用 `exclude=True, repr=False`。
因此常规 `model_dump()`、`model_dump_json()` 和对象 repr 不会包含它。
它仍然是敏感的内存数据，不能主动读取后写入日志。
这也意味着常规序列化不适合持久化原生协议历史；当前实现只支持请求内回放。

## OpenAI 与 DeepSeek 的边界

| 项目 | OpenAI | DeepSeek |
|---|---|---|
| 本次续接方式 | 显式回放完整历史 | 显式回放完整历史 |
| reasoning | 保留原生项及 `encrypted_content` | 保留原生项的 `content` 扩展字段 |
| 请求附加参数 | `store=False`、`include=["reasoning.encrypted_content"]` | 不发送 `store`、`include` |
| `previous_response_id` | 服务端存储模式可用，本实现不用 | 无状态 API 不支持 |
| Function Call 配对 | `call_id` | `call_id` |

OpenAI 的 `previous_response_id` 可以续接服务端状态；此时不应同时重复回放
同一批历史。本次选择完整回放，统一支持不保存服务端状态的运行方式。
显式请求加密 reasoning 兼容现有模型；当前官方文档说明无状态模式也可默认返回它。
DeepSeek 的 reasoning 文本仅作为协议状态回传，不拼入最终答案。

本实现针对同步、非流式 Responses API 和项目已注册的 function 工具。
不宣称支持 Chat Completions、其他兼容网关或所有内置工具协议。
若 Provider 返回 reasoning 项却没有该模式所需的续接内容，则在执行工具前失败，
而不是静默丢弃后继续调用。

官方依据（核对日期：2026-10-27）：

- [OpenAI Function Calling](https://developers.openai.com/api/docs/guides/function-calling)
- [OpenAI Reasoning](https://developers.openai.com/api/docs/guides/reasoning)
- [DeepSeek Responses 兼容性表](https://api-docs.deepseek.com/guides/responses_api/)

## 验证与复现

协议测试使用真实 OpenAI SDK 和 `httpx.MockTransport`，断言 HTTP 请求 JSON，
不访问外部模型，也不需要 API Key。

```bash
python -m scripts.run_tests -q --tb=short tests/test_responses_protocol.py \
  tests/test_openai_adapter.py tests/test_research_agent.py \
  tests/test_agent_provider_safety.py tests/test_agent_llm_adapter.py
python -m scripts.run_tests -q --tb=short
```

覆盖两家 Provider、多工具、连续两轮工具调用、成功和失败结果配对、无 reasoning、
最终答案、截断响应、缺失协议字段、跨 Provider 拒绝与跨请求状态隔离。
旧测试中的虚拟 SDK 调用项已改用 SDK 模型；call_id 断言仍然保留。

真实冒烟默认不执行模型调用：

```bash
python -m scripts.smoke_responses_protocol
```

仅在自愿启用付费调用并配置相应环境变量后执行：

```bash
python -m scripts.smoke_responses_protocol --provider openai --enable-paid-call
python -m scripts.smoke_responses_protocol --provider deepseek --enable-paid-call
```

使用 `OPENAI_API_KEY` / `DEEPSEEK_API_KEY`，模型可由对应 `*_MODEL` 或 `--model`
指定。脚本只执行本地 marker 回显工具，不访问论文或数据库；最多三次模型调用、
两次工具调用。调用次数限制并非费用上限。脚本关闭 SDK 客户端并只输出状态与用量。
此冒烟证明协议闭环，不评价论文检索或答案的语义质量。

本次未执行任何真实付费模型冒烟；协议结构测试通过不代表真实 Provider 已验收。

本次实际验证：针对性测试 53 项通过；完整测试入口 493 项通过、0 项失败。
两组都有 6 条现有依赖弃用警告。默认冒烟命令返回 `No model called`。
新增协议文件包含 27 个参数化测试用例；旧实现运行首批测试为 12 失败、2 通过，
其中失败覆盖 reasoning 丢失和错误的 JSON 历史识别。

## 给初学者的解释

### 为什么需要多轮调用？

模型不能直接读取 DocuRAG 数据库。第一轮提出 `search_chunks` 请求，
`ResearchAgent.run()` 让 `ToolExecutor` 真正查询，再把结果发送给模型。
模型可能根据结果继续请求 `get_evidence`，所以一次问答可能包含多次模型请求。
本次测试用三次模型请求验证了“两轮工具调用，再给最终答案”的流程。

### 为什么必须关联 Function Call 和 Tool Result？

一次响应可以同时包含 A、B 两个请求，A 成功而 B 参数错误。
`ToolCall.call_id` 是配对标识，回传时变为 `function_call_output.call_id`。
只按工具名配对无法区分两个同名 `search_chunks` 调用。
测试直接检查下一次 HTTP 请求中 A/B 的 ID 和成功/失败状态是否对应。

### Reasoning item 做什么？

它是 Provider 协议中的续接状态，帮助模型继续完成工具调用前的处理。
程序不需要理解、展示或改写其中内容：`ProviderState.items` 保存它，
适配器把它放回下一次请求。OpenAI 的加密内容尤其不应被当成普通答案。

### 为什么普通 JSON 文本不够？

文本 `[{"call_id":"A", ...}]` 对 Provider 仍然只是 assistant 说的一段话，
不会天然建立工具调用关系。旧适配器需要解析文本猜测其身份，且无法恢复
此前丢掉的 reasoning。现在 `LLMMessage.tool_calls` 明确表达调用意图，
真实响应另由 `provider_state` 保留完整协议结构和原始参数字符串。
即使参数 JSON 非法，也保留原始请求，并由 Executor 拒绝后回传结构化错误。

### 为什么 Mock 通过还不够？

`MockLLMAdapter` 按预设返回答案，不会像服务端那样检查完整协议。
本次增加一层更强的结构验证：用真实 SDK 序列化请求，并检查模拟 HTTP 收到的 JSON。
这能发现字段丢失、错误配对和 Provider 参数混用，但无法验证实际账号权限、
服务端实现、模型行为或网络状况；这些仍需要显式真实冒烟。
