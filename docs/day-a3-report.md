# A3：让 Agent 用上混合检索

## 问题

Day 10 做的 RRF 融合是项目里唯一有量化数据的检索能力（`evaluation/results/README_day10.md`），
但 Agent 链路一次都没调用过：`research_planner` 把每个任务的 `mode` 写死成 `literal`，
`SearchChunksArgs.mode` 的 `Literal` 里连 `"hybrid"` 都不接受。

结果是"混合检索"和"Agent"在简历上是两件互不相干的事——检索评估的数字来自
`/search/orchestrated`，Agent 的答案来自另一条只做 `ILIKE '%query%'` 的路径。

## 改动

| 文件 | 改动 |
|---|---|
| `app/agent/tool_schemas.py` | `SearchChunksArgs.mode` 增加 `"hybrid"` |
| `app/agent/paper_tools.py` | 新增 `search_chunks_hybrid()`；handler 按 mode 分发；新增 `HybridRetrievalError` |
| `app/agent/research_supplement.py` | 补检任务 `mode` 由 `literal` 改为 `hybrid` |
| `app/agent/tool_executor.py` | docstring 明确"预算按模型提出的调用计数" |
| `scripts/compare_agent_literal_hybrid.py` | 新增，同一问题下 literal vs hybrid 的证据数量对比 |
| `tests/test_agent_paper_tools.py` | +3 例：融合命中、单路失败降级、双路失败报错 |
| `tests/test_research_supplement.py` | +2 例：补检 mode、图执行时只有补检升级 |
| `tests/test_research_planner.py` | +1 例：初检必须保持 literal |

## 为什么只让补检升级，而不是让 planner 直接选 hybrid

两条路都能"用上混合检索"，但可归因性不同：

- 初检就 hybrid：所有检索都变成两路融合，`evidence` 变多的原因无法归因到具体机制。
- 初检 literal → 补检 hybrid：`literal` 召回不足是**触发条件**，hybrid 是**响应**。
  这条链路可以一句话讲清："首轮 ILIKE 短语匹配召回不足，缺失字段触发补检，
  补检改用 literal+FTS 的 RRF 融合"。面试追问"你怎么知道混合检索有用"时，
  直接给下面的对比表。

代价是：如果首轮 literal 已经召回充分，补检不会发生，hybrid 也就不会被用到。
这是有意的——省预算，且不掩盖 literal 本身的召回问题。

## 预算语义

`mode="hybrid"` 内部会构造 `SearchOrchestrator` 并执行两个 `KeywordRetriever`，
但对模型仍然只是 **1 次工具调用**：`ToolExecutor.call_count` 在工具入口递增一次。

不要把内部 Retriever 注册成独立工具。那会同时造成两件坏事：预算被放大一倍，
模型可以绕过白名单直接指定检索后端。这条已写进 `ToolExecutor` 的 docstring。

## 降级路径

`SearchOrchestrator` 本身已经按 retriever 隔离异常（`execution_log` 里记 `failed`，
继续执行下一路），所以单路失败不会让工具整体报错。补充了两点：

1. 每路检索跑在独立 `SAVEPOINT` 里（复用 `run_with_savepoint`）。
   PostgreSQL 中一条语句报错会把整个事务标记为 aborted，没有 SAVEPOINT 的话
   第二路也查不了——"降级"就成了空话。
2. 两路**全挂**时抛 `HybridRetrievalError`，而不是返回空列表。
   返回 `[]` 等于告诉模型"库里没有匹配"，那是在撒谎；`execution_error` 才是事实。

**没有**在 `output` 里加 `"degraded": true`。原因是硬约束：
`collect_evidence()` 只接受 `list[SearchResult]`，把 output 换成 dict 会让
**全部证据被静默丢弃**——这比缺少一个降级标记严重得多。降级信息改为写结构化日志
（`event=agent_hybrid_retrieval`，带 `degraded` / `failed_retrievers`），
语义与 `/search/orchestrated` 的 `execution_log` 保持一致。

## 测试修正（首次运行失败）

首轮全量测试 `test_search_chunks_hybrid_fuses_literal_and_fts` 失败：

```
AssertionError: assert 'duplicate_call_id' == 'success'
```

**原因在测试夹具，不在被测逻辑。** `run_tool()` 把 `call_id` 固定成
`test_{name}`，而这个用例在同一个 `ToolExecutor` 实例上连着调了两次
`search_chunks`（先 literal 后 hybrid）。`ToolExecutor.execute()` 用
`_seen_call_ids` 去重，第二次调用在进入 Handler 之前就被拦下返回
`duplicate_call_id`——hybrid 分支一次都没跑到。

修复：`run_tool()` 增加可选 `call_id` 参数，该用例给两次调用分别指定
`hybrid_case_literal` / `hybrid_case_hybrid`。**没有放宽任何断言**，
`literal.output == []`、`retrieval_source == "postgres_fts"`、
`isinstance(hybrid.output, list)` 全部保留。

顺带确认了两路在真实 SQL 上的行为是否与用例假设一致：

- literal 走 `Chunk.content ILIKE '%fraud detection%'`，而语料是
  "fraud rings. Detection improves"，不连续 → 必然 0 条；
- FTS 走 `websearch_to_tsquery('simple', ...)` → `fraud & detection`（AND），
  两个词都在 → 命中 1 条。

## 实测

命令（项目根目录、`.venv` 内执行）：

```bash
python -m scripts.compare_agent_literal_hybrid --mode all --first 31 --second 32
```

脚本对同一问题、同一检索词只切换 `mode`，用 `collect_evidence()` 统计真实
可用证据，并列出 hybrid 新增 / literal 独有的 chunk ID。

覆盖的 5 个问题：

1. Compare the detection methods used in document 31 and document 32.
2. Compare the datasets and experimental conditions in document 31 and document 32.
3. Compare the evaluation metrics reported in document 31 and document 32.
4. Compare the main experimental findings in document 31 and document 32.
5. Compare the similarities and differences in deepfake detection between document 31 and document 32.

| 文档 | 检索词 | literal 证据 | hybrid 证据 | 净增 | hybrid 新增 chunk | literal 独有 chunk |
|---|---|---|---|---|---|---|
| 31 | model | 5 | 5 | +0 | 73, 74, 155 | 48, 49, 50 |
| 32 | model | 5 | 5 | +0 | 400 | 325 |
| 31 | dataset | 5 | 5 | +0 | 82 | 80 |
| 32 | dataset | 5 | 5 | +0 | 365 | 335 |
| 31 | evaluation | 5 | 5 | +0 | 167 | 94 |
| 32 | evaluation | 3 | 3 | +0 | - | - |
| 31 | results | 5 | 5 | +0 | 182, 199, 200 | 88, 91, 95 |
| 32 | results | 3 | 3 | +0 | - | - |
| 31 | detection | 5 | 5 | +0 | 69, 200 | 47, 59 |
| 32 | detection | 5 | 5 | +0 | 338 | 312 |

合计：literal 46 条，hybrid 46 条，**净增 +0 条**。

## 结论

**在这 10 组对比上，hybrid 的证据条数净增为 0。** 但直接把它读成
"RRF 没有作用"是错的，这张表里有三个必须一起看的事实。

### 1. 条数指标被 `limit=5` 结构性封顶

10 行里有 **8 行 literal 已经顶到 limit=5**，hybrid 再强也只能是 5。
这是天花板效应：分母没变，指标就失去分辨力，与 hybrid 好坏无关。

剩下 2 行（doc 32 的 `evaluation` / `results`）literal 只有 3 条，本应
是唯一能体现"补齐召回"的场景，结果 hybrid 仍是 3 条、且无新增 chunk。
说明这两行在 doc 32 里含该词的候选本身就少于 3 条，两路看到的是同一批。

### 2. 真正发生的事是**替换**，不是**增补**

10 行合计 **13 / 46 个位置（28%）被换掉了**——hybrid 融进来的
73、74、155、400、82、365、167、182、199、200、69、338 这些 chunk，
在 literal 的排序里根本没进前 5。同时 48、49、50、325、335、94、88、
91、95、47、59、312 被挤了出去。

也就是说 hybrid **改变了召回集合**，只是总量不变。这一点在条数指标上
完全不可见——这是本报告最该被记住的结论：**条数相同 ≠ 结果相同**。

### 3. 因此不能用这张表论证 hybrid 更好

本语料上的实测只能证明两件事：

- 补检改用 hybrid **不会减少**可用证据（每行都不低于 literal）；
- hybrid 会换入一部分 literal 排名之外的 chunk（28% 的位置被替换）。

但"换入的更好"没有被证明。要判断 hybrid 是否真的有用，需要质量指标，
不是条数：

| 需要的指标 | 现状 |
|---|---|
| 召回是否覆盖评估题所需的目标 chunk | 未统计 |
| 同一批问题下引文核验通过率（`citation_audit.supported / total`） | 未统计 |
| 拒答正确率（库里没有答案时是否拒答） | 无负样本，A6 才做 |

**结论一句话**：A3 让 Agent 真正用上了 RRF 融合，链路是通的、有测试锁住；
但"混合检索带来了增益"这个说法在本语料上**没有证据支持**，净增为 0。
面试或简历里只能讲"接入并验证了融合链路 + 降级语义"，不能讲"提升了召回"。

## 局限

- 只有 literal 与 FTS 两路，没有向量检索（本项目刻意不做 embedding）。
- hybrid 会把两路结果融合成最多 `limit` 条（工具上限 5）。实测表明
  **即使 literal 命中小于 5 条，条数也未必增加**——还要求存在"池外"候选，
  而本语料那 2 行恰好没有。原假设"小于 5 条就会变多"已被数据修正。
- `SearchResult.retrieval_source` 仍标注原始来源（`postgres_literal` / `postgres_fts`），
  没有引入 `"rrf"` 这个新值，避免改动 `/search` 既有契约。
- 对比只统计"可追踪证据条数"，不评估相关性质量——条数多不等于回答更准，
  条数相同也不等于结果相同。
- 只测了 doc 31/32 两篇、5 个问题、10 组检索词，样本量小，不能外推到全库。
