# P1-1C Candidate Trace 完整验收报告

## 结论：BLOCKED

在本轮受控样本中，Trace 开关两侧的 PostgreSQL SQL 次数和业务结果一致，并发 mock Agent 的 context 未发生跨请求串扰。但全量 pytest 仍有 **6 failed、979 passed、6 warnings**；因此按任务明确的“所有必要测试通过”条件，Candidate Trace / P1-1 **不能宣布正式验收完成**。不能把策略冲突自行当作测试废除授权，也不能据此声称已证明生产环境长期或所有并发场景无问题。

## 一、六项历史失败逐项审计

代码依据：`app/agent/evidence.py::_collect_evidence` 当前保守策略在普通搜索结果之间按首次出现保留，只有成功精确读取优先；满池后不同文档、不同页或较小 chunk ID 本身不构成质量优势。同输入确定，**输入排列变更可能影响输出**。这是此前修复回归时采用的工作区行为，并不表示用户已放弃 P1-1 既有跨文档召回护栏。

| 失败测试 | 实际断言与生产行为 | 审计判断和新的验证依据 |
|---|---|---|
| `test_candidate_order_permutation_is_deterministic` | 同一批候选正反排列，要求结果及顺序完全相同；当前普通结果依输入先后取前 N | 直接冲突。相同输入可重复不等于置换不变；输入顺序承载检索结果顺序，因此不能直接认定旧断言无价值。需决定新排序契约并覆盖固定输入稳定、重排时的预期、引用保留与召回损益。 |
| `test_multi_document_coverage` | 三文档候选要求全部文档进池；第 3 个文档候选位于池满后 | 保守策略不会仅凭新文档替换。旧测试把覆盖隐含当成质量优势，不能证明候选更相关；但它暴露了真实跨文档遗漏风险，需与可证质量信号及覆盖护栏一起重新设计。 |
| `test_no_early_return_all_results_participate` | 先两组充满文档 31，后续文档 58 的候选必须入池 | Collector 已读取全部输入，但普通候选因容量未入选；测试名称不能单凭失败证明循环提前 return。应区分“扫描”和“选择”，后者与保守策略冲突，仍是覆盖风险。 |
| `test_pool_full_later_result_target_enters` | 前 10 条同页，要求后续另一文档候选入池 | 后续普通搜索不具有可证明的质量优势，当前不会替换；测试描述中的“低价值”缺少标签。不能据此删除对跨文档问题的覆盖要求。 |
| `test_pool_full_rejects_low_value_same_page_chunk` | 同页 20 条加另一文档候选，要求跨文档入池 | 与上项同类：同页不等于重复或低价值。需要有证据的互补性/重复性标签及容量取舍测试。 |
| `test_collector_replaces_same_page_redundancy_with_new_document` | 10 条同页后新增另一文档，要求两文档都存在 | 当前保守策略不会仅以文档差异替换。测试可作为未来跨文档覆盖目标，不能凭无标签样本断言新候选质量更高。 |

这些断言没有被删除、跳过或放宽。可将它们称为与当前实现冲突的旧策略预期，但不能无审批改写；仍有实际覆盖退化和 P1-1 验收口径冲突。下一轮先冻结产品契约和具备人审质量信号的测试数据，再决定哪些断言需保留或经批准替换。

## 二、PostgreSQL 隔离对照

新增 `tests/test_p11c_acceptance.py`，使用已有 `db_session`：fixture 明确检查数据库名为 `docurag_test`，在外层事务中建立同一组 3 个真实 chunk，结束回滚。两次调用使用相同 session、参数、数据、工具 call_id 和 Collector；SQLAlchemy `before_cursor_execute` 挂在同一连接上，分别统计所有 cursor execute（包括 hybrid 的 SAVEPOINT/RELEASE），不含 fixture 创建。比较工具 status、error_type、完整输出、最终 evidence 的所有字段和顺序。

| 路径 | Trace 关闭 SQL | Trace 开启 SQL | 结果 |
|---|---:|---:|---|
| literal 命中 | 2 | 2 | success、3 条，内容和顺序一致 |
| FTS 命中 | 2 | 2 | success、2 条，一致 |
| 省略 mode，literal 空后 AND-FTS fallback | 3 | 3 | success、1 条，一致；实际捕获 fallback reason |
| hybrid | 8 | 8 | success、2 条，一致；计数包括 savepoint 语句 |
| 空白查询参数校验 | 0 | 0 | `invalid_arguments` / `ValidationError` 一致 |

本测试 `6 passed` 中五项为以上数据库场景，一项为并发 mock Agent。数据创建/回滚属于明确授权的隔离测试库写入，没有向 `docurag_dev` 写入；不能从本样本推断各种数据库故障、连接池重连和高并发负载均已覆盖。计数是 cursor execute 次数而不是只统计 SELECT；没有实际模型调用。测试命令：

```bash
APP_ENV=test AUTH_ENABLED=false ENV_FILE=.env.test LLM_PROVIDER=mock \
.venv/bin/python -m pytest -q -s tests/test_p11c_acceptance.py --disable-warnings
```

## 三、并发与故障隔离

四个线程并发运行独立 `ResearchAgent`、独立 `TraceCollector` 和相同 `call_id=call_1`，用 barrier 同时启动；每个任务独立绑定 `case_id`。两个正常请求以及一个 Trace sink `on_tool` 故意抛错的请求均 `completed`、各 1 次工具及 2 次 mock LLM 调用；另一个 mock LLM 故意抛错的请求为 `llm_error`，无候选记录。所有出现的候选均匹配所属 `case_id` 与 `call_id`，故障请求没有污染其他 collector。该测试是并发 Agent 对象，不是多进程或真实 HTTP 服务压测；此前已有 asyncio ContextVar 隔离测试。Trace sink 故障不得改变 Agent 返回这一场景通过，未测所有 sink 写入/进程崩溃或持续高负载情形。

同一固定候选快照对 63 题重新运行 Trace 关闭/开启，最终完整 evidence 列表（顺序、内容、定位）63/63 一致。真实 PostgreSQL 对照未把 `elapsed_ms` 作为相等字段：该墙钟测量天然会波动，不能称全部 HTTP 响应字节一致。无真实模型调用，故不能由本轮证明付费 provider 的计费、token 或端到端时延。

## 四、历史候选与质量信号分析

读取 `collector_candidates.json` 和已有 A/B/C 最终证据进行离线投影；候选源是实际数据库查询，但查询按锚点和宽泛词构造，**不是历史模型的真实工具调用轨迹**。同一 chunk 在多个查询里会出现多次，以下是 1,223 条 occurrence，不是去重后的证据数；当前 C 保守选择：

| 来源 / 分数类型 | admitted | deduplicated | rejected |
|---|---:|---:|---:|
| literal / constant | 601 | 116 | 305 |
| FTS / fts_rank | 8 | 71 | 122 |

查询内 rank=1 的 406 次出现中，128 admitted、136 deduplicated、142 rejected。原因是先前普通候选与容量限制，而非质量排序；literal 的常数分和数据库顺序不能认定事实相关性。该构造把 broad literal 查询放在前面、FTS 多在后面，严重影响分布，因此这些数不代表生产检索的接纳率，不得与其他模式 score 直接比较。重复是同 ID 多次出现，不等于不同 chunk 的正文重复。

此前固定历史回答与构造池比较的 12 处 A 可定位→B 不可定位，在现有 `audit_answer_citations` 分类中 **12 为 unsupported、0 为 page_mismatched**。这是在默认 ±1 页容差下的结果，表示 B 池中找不到匹配的声明；不等于原文页码一定正确、确定发生了 document/chunk 错归属或事实错误。此前识别的具体 12 个声明和替换原因见 `docs/p1-1-collector-regression-review.md`。C 恢复 A 的这 12 处，但同时放弃 B 的 49 处新可定位声明及离线锚点增益；用户问及“定位正确、页偏移、来源不匹配、事实支持不足”时必须分开：

- **定位可用**：仅表示解析出的引用在当前池满足现有匹配和页码容差，不等于原文支持结论。
- **页码偏移**：有匹配候选但声明页与其区间偏差超过容差；这 12 条按当前核验器未落入此类，不排除解析或候选构造限制。
- **来源不匹配**：需要验证声明的 document/chunk 是否真实对应同一文档及原文；unsupported 本身只说明当前池无匹配，不能确定是模型错引、Collector 淘汰或历史轨迹缺失。
- **事实支持不足**：需要对具体主张和引用原文及上下文进行独立人工审查；Trace、排名、score、引用定位都无法替代。

原始快照含构造的 B-0 查询、非真实在线耗时，也没有原始历史前融合事件。Trace failure 会被吞掉以保护业务，缺失事件本身不可解释为候选不存在。应保留 provenance 与缺失率、各声明的得失和人工审查记录，不能用高召回抵消错引或错误事实。

## 五、测试、冻结及后续

- 本轮新增 `tests/test_p11c_acceptance.py`；全量测试在测试库和 mock provider 下执行：`979 passed、6 failed、6 warnings`。六项没有变更或豁免。测试库的 fixture 在事务中临时写入并回滚。
- SHA256：候选 `9f12ea2bb58ef44d71906728108b969d10529edd927b425e0d37790b353f8d13`、题集 `bcea2a7973b84b9ba71fbb0dd2a638c9ccefdf0c87bd8f220ab6b4cd5fd75d36`、M6-B `00ed2cdbac5a3314ff38a921066a9a5f14d2ac5453d5346717595de61aff9d09`、M6-C manifest `8861ace58903d175e4f278fc0d015dd3337ed1e523e6e5ee45b294770a36b6f0`，与先前记录一致；manifest `.sha256` 校验通过。
- 本轮没有修改 Collector 算法、生产 API、预算、历史数据或冻结文件，也没有调用付费模型、部署、提交或推送；工作区原有大批未提交改动保留。
- 建议先解决六项断言背后的产品契约：在不把不同页面/文档当作高质量代理的前提下，为检索相关性、互补性和已核实引用建立可解释证据与明确的容量取舍标准，获得批准后再修改算法或测试。然后重跑全量、加入真实并发 HTTP 与数据库异常/长时间压力测试，核验 Trace 容量、隐私和完整率，再判断正式验收。
