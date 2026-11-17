# A5：韧性——重试、预算、成本

## 问题

三件事都没有做：

1. `openai_adapter.py:50` 显式 `max_retries=0`，SDK 不自带重试；
   `research_agent.py:146` 遇 429 直接把整轮对话判死。
   `requirements.txt:33` 里的 `tenacity` 一次没被 import 过。
2. token 只统计不限制。一次异常长的对话可以把当天额度烧完而没有任何拦截。
3. 用量不落库。事后无法回答"这次请求花了多少、哪个用例最贵"。

## 改动

| 文件 | 内容 |
|---|---|
| `app/core/config.py` | `LLM_MAX_RETRIES=3`、`LLM_RETRY_INITIAL_WAIT_SECONDS=0.5`、`AGENT_MAX_TOTAL_TOKENS=60000` |
| `app/core/logging_config.py`（新） | `ensure_stream_handler()`，收敛三处重复的 handler 代码 |
| `app/agent/openai_adapter.py` | tenacity 重试、`event=llm_call` 日志、用量记账、`_parse_response` 拆分 |
| `app/agent/llm_usage.py`（新） | `record_llm_usage()`，失败只记 warning |
| `app/models/llm_usage.py`（新） | `LLMUsageRecord` |
| `alembic/versions/a5b1c2d3e4f5_add_llm_usage.py`（新） | 建表 + 两个索引 |
| `app/agent/research_agent.py` | `max_total_tokens` + `budget_exceeded` 状态 |
| `app/schemas/agent.py` | `status` Literal 同步 |
| `app/api/agent.py` | 装配重试参数、预算与记账器；改用 logging 助手 |
| `app/agent/tool_executor.py`、`app/api/agent_research.py` | 改用 logging 助手（修 A2 留下的 root WARNING 问题） |

## 关键决策

### 1. 重试只覆盖「可能自愈」的故障

```
RateLimitError(429) / APITimeoutError / APIStatusError(>=500)  → 重试
AuthenticationError(401) / BadRequestError(400) / 其余 4xx     → 不重试
```

401 重试三次只会把一次失败拖成 4 倍耗时，还掩盖真正的配置错误。
判定放在 `is_retryable_llm_error()`，顺序是**先排除 4xx，再判断 429**——
因为 `RateLimitError` 是 `APIStatusError` 的子类，顺序写反会把 401 也当成可重试。

`max_retries=3` 是"重试次数"，**总尝试次数是 4 次**。测试里断言的是 4 次，
避免"3 次重试"被误读成"总共 3 次请求"。

### 2. `with attempt:` 不是风格问题，是功能问题

tenacity 的迭代器必须这样用：

```python
for attempt in retrying:
    with attempt:
        response = create()
```

异常要由 `AttemptManager.__exit__` 捕获并 `retry_state.set_exception(...)`。
初版我把 `raise` 直接抛出 for 循环——异常穿透生成器，`Retrying` 收不到结果，
**重试会静默失效**，且表面上"代码里有 tenacity"。已按官方语义修正。

### 3. 退避参数用 `multiplier`，不用 `initial`

tenacity 9.2.1 的 `wait_exponential_jitter(initial=...)` 会发
`DeprecationWarning` 并把值转成 `multiplier`；同时传两者直接 `ValueError`。
所以退避写 `multiplier=retry_initial_wait`。
`retry_initial_wait=0` 时走 `wait_none()`，测试不产生真实等待。

### 4. 预算在「下一次调用之前」判，不没收已付费的回答

```python
if total_tokens >= max_total_tokens and not response.is_final:
    return finish("budget_exceeded", ...)
```

预算要拦的是"还要不要再花一次钱"。如果模型已经给出最终回答，
把这笔已经付过费的答案丢掉，既不省钱也不增加安全性。
所以"超预算但已拿到最终回答"返回 `completed`，其余情况返回 `budget_exceeded`。

`budget_exceeded` 是**保护生效**，不是故障，HTTP 仍返回 200。

### 5. 用量流水：成功和失败都记

失败的调用同样消耗额度（429 重试、超时、截断都计入账单），
只记成功会系统性低估成本。因此 `generate()` 用一层 try 包住
「调用 + 解析」，异常路径记 `status="error"`。

比任务书 T4 多两列，理由：

| 列 | 为什么加 |
|---|---|
| `total_tokens` | provider 直接给出，避免 `input+output` 重算导致口径不一致 |
| `error_type` | 只有 `status="error"` 无法定位是哪类故障 |

写库失败三重保护：`record_llm_usage` 内吞异常 → adapter `_record_usage` 再兜一层
→ 最外层只 `logger.warning`。**LLM 调用不会因为记账失败而失败**。

### 6. 顺手修掉 A2 留下的日志黑洞

A2 发现 `uvicorn` 下 root 停在 WARNING，`docurag.agent.tools` 的审计日志
在生产根本不会输出，当时因为"改全局配置影响面大"留到 A5。
现在抽了 `ensure_stream_handler()`，`tools` / `citations` / `research` / `llm` / `usage`
统一走它，`propagate=True` 保留（`caplog` 靠 root 捕获）。

## 验收

| 编号 | 内容 | 结果 |
|---|---|---|
| V1 | 429 连续失败：尝试 4 次后抛原异常，日志 4 条 `attempt` | ✅ `test_rate_limit_is_retried_until_exhausted` |
| V2 | 400 / 401 / 非 provider 异常：零重试 | ✅ 3 例全绿 |
| V3 | 超预算 → `budget_exceeded`，HTTP 200 | ✅ 5 例全绿（含 HTTP） |
| V4 | 每次调用都有 `llm_usage` 记录；库不可用时主流程仍成功 | ✅ 6 例全绿 |
| V5 | 全量 ≥ N0 | ✅ **587 passed**（565 + 22） |

新增用例实际是 **22** 例：重试 7 + 预算 8 + 记账 6，再加上补权限缺口时新增的
`test_app_role_can_write_llm_usage` 1 例。首轮预估 22 是我把
`test_non_positive_budget_rejected` 的参数化算多了 1 例，那次 586 的算术是
565 + 21；补第 22 例后为 565 + 22 = **587**，与最终全量输出一致。

### 首轮执行：6 例失败，全部是夹具问题

| 失败用例 | 根因 | 修法 |
|---|---|---|
| `test_agent_budget.py` 4 例 | 夹具固定 `input_tokens = total_tokens - 10`，而这些用例故意构造 `1` / `5` 这种总量，得到负数，被 `LLMUsage` 的 `ge=0` 在**构造阶段**拒绝 | 抽出 `usage_for()`，用 `output = min(10, total)` 拆分，保证两项非负 |
| `test_agent_provider_config.py` / `test_agent_deepseek_config.py` 各 1 例 | 两处 `SimpleNamespace` 是 `Settings` 的测试替身，缺少 A5 新增的 `LLM_MAX_RETRIES`、`LLM_RETRY_INITIAL_WAIT_SECONDS` | 补齐字段，并**新增断言**验证重试参数真的被透传（用非默认值） |

两类都不是被测逻辑的问题：预算判定顺序、`budget_exceeded` 状态、重试分支一行未改。

值得记的一点：第一条其实是我自己写的"防假通过"用例（`test_tool_call_response_uses_declared_usage`）
没能拦住的缺口——它只校验了 `total_tokens`，没校验拆分数值是否合法。
批量用例在 `build_agent()` 里构造响应时就抛错，因此四条一起红，看起来像四个 bug，实际是同一个。

## 迁移与手工验证

**已执行**（2026-11-17）：开发库与测试库均完成
`ef77a147eea7 -> a5b1c2d3e4f5, add llm usage`。

```bash
cd ~/projects/docurag

# 开发库
.venv/bin/python -m alembic upgrade head

# 测试库（.env.test 里有 MIGRATION_DATABASE_URL）
ENV_FILE=.env.test .venv/bin/python -m alembic upgrade head
```

确认表存在时**不要**用 `psql -d docurag_dev`：本机 OS 账号是 `administrator`，
PostgreSQL 里没有同名 role，会直接
`FATAL: role "administrator" does not exist`。必须显式给主机和迁移账号：

```bash
psql -h 127.0.0.1 -U docurag_migrator -d docurag_dev -c "\d llm_usage"
```

### 应用账号权限：已确认缺失并修复

`docurag_app` 与 `docurag_migrator` 是两个账号，前者只负责运行时读写。
实测结果：表存在（`owner = docurag_migrator`），但应用账号写入直接失败——

```
psycopg.errors.InsufficientPrivilege: permission denied for table llm_usage
```

这正是本报告开头担心的静默失败：记账异常只记 warning，**表会一直是空的，
接口却全部返回 200**。原先的 21 条记账用例全部使用假 Session，一条也发现不了。

**修复**：新增迁移 `b7c9d2e4f6a8_grant_app_role_privileges.py`，做两件事：

1. 给已存在的表与序列补授权（`GRANT ... ON ALL TABLES/SEQUENCES`），修复当前缺口；
2. 设置 `ALTER DEFAULT PRIVILEGES`，让迁移账号**以后**新建的表自动继承权限。

没有第 2 步的话，下次加表会重复踩同一个坑。迁移用
`SELECT 1 FROM pg_roles WHERE rolname = 'docurag_app'` 做存在性保护，
在没有该角色的环境（CI / 单一超级用户）会无副作用跳过，不会中断升级。
`downgrade` 只撤销默认权限与 `llm_usage` 上的授权——
`ON ALL TABLES` 无法区分"本迁移新给的"与"本来就有的"，全量回收可能
让一个正常运行的库突然写不进去；权限不是数据，无法精确还原。

**回归用例**：`test_app_role_can_write_llm_usage`，用真实数据库连接
断言 `has_table_privilege(current_user, 'llm_usage', 'INSERT')` 为真并实际
`INSERT + flush` 一次。这类问题只有真实连接能发现。

**验收确认（2026-11-17）**：授权迁移在开发库与测试库执行后，
`.venv/bin/python -m scripts.run_tests -q --tb=short` 全量 **587 passed**，
无新增 skip；新用例在授权迁移之前为红、之后为绿，说明它确实测到了权限而非只测到表存在。

修复后可用同一段脚本复核（事务回滚，不留下脏数据）：

```bash
cd ~/projects/docurag && .venv/bin/python - <<'PY'
from sqlalchemy import text
from app.db.session import engine

with engine.connect() as conn:
    trans = conn.begin()
    try:
        print("table:", conn.execute(
            text("select to_regclass('public.llm_usage')")).scalar())
        print("owner:", conn.execute(
            text("select tableowner from pg_tables where tablename='llm_usage'")).scalar())
        print("app insert ok, id =", conn.execute(text(
            "insert into llm_usage (provider, model, status, input_tokens, "
            "output_tokens, total_tokens, latency_ms) "
            "values ('probe','probe','success',0,0,0,0) returning id")).scalar())
    finally:
        trans.rollback()
PY
```

打印出 `app insert ok, id = ...` 就说明权限已补齐。
若仍报 `InsufficientPrivilege`，说明授权迁移没在该库执行：

```bash
cd ~/projects/docurag
.venv/bin/python -m alembic upgrade head                      # 开发库
ENV_FILE=.env.test .venv/bin/python -m alembic upgrade head   # 测试库
```

**不要**用手敲 `GRANT` 代替迁移。手敲只修当前这一个库，
下一个人拉到代码后建新库仍会踩同一个坑，而且这次踩到的是
"表为空但接口正常"——比报错难查得多。

其余记账用例仍注入假 Session，`client` 夹具走 mock provider
（不经过 `OpenAIAdapter`），因此只有 `test_app_role_can_write_llm_usage`
这一条会真实写库。

## 局限

- **重试不覆盖连接中断**：`APIConnectionError`（非超时）当前不重试，
  任务书只列了限流、超时、5xx。要放宽只需改 `is_retryable_llm_error` 一行。
- **预算按单轮累计**：多轮对话（A6 的 checkpointer）需要把历史用量带进下一轮，
  否则每轮都从 0 开始算。
- **`llm_usage` 无清理策略**：纯追加表，长期运行需要按 `created_at` 归档。
- **记账与响应不同步**：写入发生在返回前，但失败被吞掉，
  因此"表里有记录"能证明调用发生过，"表里没有"不能证明没调用过。
- **重试会放大延迟**：最坏情况一次调用多等约 3.5 秒（0.5+1+2 退避）。
  长对话没有 SSE 时，前端超时风险上升，这是 A6/SSE 要解的问题。
