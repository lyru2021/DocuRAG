# P1-1 证据质量信号审计与设计

## 审计结论和边界

当前链路已经能在一次请求中取得来源、定位、查询内位置和部分分数，但 Collector 最终仅保留定位及正文，无法根据最终证据重建各查询的排名、分数、查询或融合来源。最小下一步应先建立**仅评估侧的内部候选旁路记录**，观察并人工校准，不立即更改选择规则。来源归属和定位是必要条件，不能推导出事实支持；文档或页面多样性也不等于证据互补。

本审计只读现有代码和离线快照，不连接数据库、不调用模型；不修改生产代码、测试、既有评估结果或冻结产物。以下统计针对构造候选，不能用于宣称真实 Agent Evidence Recall 改变。实际路径为 `app/services/chunk_search_repository.py`、`app/agent/tool_schemas.py`、`app/evaluation/agent_quality/retrieval_trace.py`；题目中对应的其他路径在当前结构下不存在。审计基于当前工作区代码，包括未提交的 P1-1 保守 Collector；它并不等同已部署版本。

## 当前数据流与字段丢失

```mermaid
flowchart LR
  Q[模型工具调用: call_id, query, mode, document_id, limit] --> X[ToolExecutor 参数校验与预算]
  X --> P[paper_tools: literal / AND-FTS / hybrid / get_evidence]
  P --> DB[(PostgreSQL Chunk + Document)]
  DB --> S[SearchResult: IDs, 页码, title, content, score, retrieval_source]
  S --> T[ToolExecutionResult: call_id, name, status, output, elapsed_ms]
  T --> L[模型上下文中的工具结果]
  T --> C[Collector: 验证、去重、有限容量]
  C --> E[AgentEvidence: IDs, 页码, title, content]
  E --> A[引用定位核验和 API 返回]
  X -.显式启用.-> R[评估 Trace: query 哈希、调用 ID、模式、结果 ID 和排名、耗时]
```

1. `ChunkSearchRepository.search` 按 parsed 文档和 chunk-document join 检索。literal 的分数固定 `1.0`，排序按 document ID、chunk_index、chunk ID；FTS 的 `ts_rank` 按该查询内降序。`SearchService` 补标题，返回 `SearchResult`，该对象包含 `score`、`retrieval_source` 和可空的 section/verification 字段。
2. `ToolExecutor` 的结果含 `call_id`、工具名称、状态、输出、调用整体 `elapsed_ms`；工具参数 `ToolCall.arguments` 本身不包含在 `ToolExecutionResult` 中。成功输出保留列表顺序；超过输出字数限制则整个结果为 `output_too_large`，不是安全截断的部分证据。绝对检索时间戳没有证据在此处保存，耗时不等于时间戳。
3. `hybrid` 经 `SearchOrchestrator` 两路 RRF（若两路成功），`rrf_fusion` 用融合分数替换代表结果的 score，但保留其代表来源 `retrieval_source`；因此 `postgres_literal` 不能单独证明该结果不是 RRF，融合分与 literal/FTS 分不可直接比较。Orchestrator 内有 `candidate_sources` 和 `fusion_method`，`search_chunks_hybrid` 只返回 `response.results`，未把这些元数据交给 Collector；生产组装也未传入其可选 fusion trace sink。
4. 默认省略模式执行 literal，空结果可内部 fallback 到 AND-FTS；显式 literal/fts/hybrid 保持对应模式。仅凭调用参数中的默认模式可能误标 fallback 的实际来源；输出的 `retrieval_source` 可区分此单路结果，但仍不足以判定 RRF。Trace 启用时另有 fallback 事件。`fts_or_enabled=False` 为默认。
5. Collector 对每条候选只取 `AgentEvidence` 的六个字段，丢弃 `score`、`retrieval_source` 及其查询内位置；去重后也不保留各次命中的来源列表。它可通过每个 `ToolExecutionResult.name/call_id` 在处理当时识别工具类别和调用，但最终对象没有这些信息。`query_id` 仅是本次 B-0 构造输入的离线 ID，不是现有在线工具协议字段；在线可低成本关联 `call_id` 与受控 query reference，但应避免将短哈希当匿名化保证。
6. 当前 `get_evidence` handler 的 SQL 同时约束 chunk ID、document ID 和 parsed 状态；其返回的 `retrieval_source` 仍写为 `postgres_literal`，应以工具名区分精确读取。当前 Collector 在有同一 key 的搜索与首次精确读取时采用精确结果，但 Collector 无原始请求参数，不能独立证明输出与请求一致；超过 10 条精确读取也不能保证全部保留。精确读取验证来源定位，不证明与问题相关或优于搜索结果。
7. `audit_answer_citations` 核验文本中识别的引用与最终池是否匹配；默认 `page_tolerant=1`，仅给文档 ID 的声明只需文档存在。它不验证引用文字是否蕴含结论，也不能保证抽取到所有引用；当前判断发生在 Agent 返回最终答案之后，模型不会根据池内最终保留情况再自动补检。

## 信号清单：已有、丢失与需要补充

| 信号 | 现有获取位置与意义 | Collector 最终保留／限制 |
|---|---|---|
| 来源与动作 | SearchResult 的 `retrieval_source`；结果的 `name`、`call_id`、status；请求模式在 ToolCall 参数 | 最终均丢失；get_evidence 被标为 literal；RRF 代表来源可能误导；工具名和匹配原始参数应同时保留为内部 provenance |
| query_id / query reference | 离线 `query_id`；Trace 可记录 query 哈希、run/case/tool ID；默认关闭 | 在线 Collector 没有 query ID、参数或哈希；无启用 Trace 时无法事后恢复；哈希可能被低熵词典反推 |
| 排名 / score | 每个检索列表顺序隐含 rank；FTS score、literal 固定 1.0；RRF score 是融合分 | 当前有序输入可恢复本次调用内 rank，但最终对象丢失；不得跨 query 或跨模式直接比较绝对分值；literal 次序是数据库顺序，不能认作可靠相关度 |
| RRF 详情 | Orchestrator 计算 `fusion_method`、`candidate_sources`，融合前列表在内存中存在 | handler 只传融合结果，来源/分路排名丢失；当前调用链的 fusion trace 未接线，不能假设历史轨迹可恢复 |
| 文档、chunk、页码、标题、内容 | SearchResult 具备；Repository 的 SQL join 与 exact read 限定归属 | 最终 AgentEvidence 保留；类型、正数、页顺序通过 Pydantic 检查并不等于真实文档存在、页码正确或来源授权；独立核对需要可信检索执行链或额外查询 |
| 内容哈希 | `Document.content_hash` 是上传文档内容哈希、可能为 null；不是 chunk 哈希；ORM Chunk 含内容 | 搜索结果没有返回文档 hash 或 chunk hash。可对已返回 content 在内存计算 chunk 指纹，无额外 SQL；若从 DB 取 document hash 可在现有标题查询扩展字段，不一定增加 SQL；需要重查原文件才可核对内容真实性 |
| chunk_index / 字符区间 | ORM Chunk 有 `chunk_index`、`start_char`、`end_char`，可为空；Repository 查询已取得 Chunk | SearchResult 未透传；可内部旁路保存现有列，不必新增 SQL 或迁移。校验跨页映射、与源文逐字一致或取上下文可能需额外查询及源文件 |
| 空、重复、相似 | 内容已返回；非空字段校验不拒绝仅空白文本；可计算精确字节哈希或归一化指纹 | 完全相同不等于无用；高相似可用字符 n-gram/Jaccard 等 CPU 指标候选，阈值需校准，不能自动删除同页互补事实或冲突证据 |
| 表格、公式、截断 | 可对已有文本计算格式特征和边界启发式；chunker/解析器及原文页信息可辅助 | 当前无可靠的表格/公式结构标签或前后文完整性标记；识别残片只能标“疑似”；精确核验可能需相邻 chunk / page 查询或原 PDF、人工审核 |
| 文档/页面覆盖 | 可由返回 ID、页区间计算 | 结构信号仅表明来源不同，不代表新事实、跨论文比较或语义互补；同页也可能互补 |
| 问题所需信息、推理链 | 单靠现有返回文本、rank、score 不可可靠确定 | 专家人工审核是当前可靠基准；可研究模型辅助判定，但不等同人工，也需要新增模型调用/成本和验证，本轮不实施 |

## 离线候选统计与可解释性

输入 `evaluation/results/p11-acceptance/collector_candidates.json` 的 SHA256 为 `9f12ea2bb58ef44d71906728108b969d10529edd927b425e0d37790b353f8d13`，以及对应 `collector_threeway.json`。一次性只读统计（条目为“每次调用返回的一行”，不是独立 chunk）：

| 项目 | 结果 / 分母 |
|---|---:|
| 题目 / 构造检索调用 / 空调用 | 63 / 410 / 4 |
| 候选行 | 1,223 |
| literal 调用 / FTS 调用 | 292 / 118 |
| literal 行 / FTS 行 | 1,022 / 201 |
| ID、页起止、标题、正文、score、retrieval_source 非空 | 各 1,223/1,223；正文空白 0 |
| `section_id`、`section_heading`、`verification_status` 为 null | 各 1,223/1,223；这些字段不适用或未提供，不应视为质量为零 |
| 按题内 `(document_id, chunk_id)` 去重后 | 908 组；1,223−908=315 次题内重复出现；63/63 题存在重复出现 |
| 全部题目跨题去重后的 `(document_id, chunk_id)` | 550 组；不能与题内分母混用 |
| 候选涉及多文档 / 同文档同页区间有多个不同 chunk | 24/63 / 63/63 题 |
| 每题每文档按 chunk 去重后，不同 chunk 正文字节完全相同 | 0 对（以 SHA-256 相同近似表示）；不代表没有高相似、重叠或跨文档重复 |

候选包含顺序、每次调用的 `mode` 和离线 `query_id`；不包含真实在线 call_id、时间、get_evidence 事件或 hybrid 结果，不能统计这些字段的在线缺失率。上述同页定义为 `(document_id,page_start,page_end)` 完全相同；`score` 非空不说明可跨模式比较。构造方式先用广泛词，再用 B-0 A 锚点原文和 B 关键词限定目标文档，故重复与命中分布有明确的设计偏倚。候选为一次独立构造，**不是 M6-B 历史工具轨迹**；历史快照没有全量候选，不能恢复真实历史选择过程。

在固定输入上，A 先到先得；B 以文档/页面覆盖和 ID 排序，C 保守先到先得、精确读取优先；该快照无精确读取，故 A/C 63 题的有序输出完全一致。先前报告中 B 相对 A 的 49 处新增、12 处失去定位，只是把同一历史回答置于不同构造池后的差异。12 处涉及 10 题：可由 ID、页码、候选顺序和 B 的替换规则解释“为什么被排出”，**不能由这些字段证明被替换证据不相关或替代内容更优**。

| 历史引用损失（case: document/chunk） | 候选中该 chunk 的查询内位置 | 可解释程度 |
|---|---|---|
| c1-001: 58/4746 | broad literal 第 2；A literal 第 1；B FTS 第 1 | 被同文档其他页和 ID 规则替换；是两条锚点之一。跨三次命中可观察，但查询 A/B 依锚点构造，不能作为独立相关性证据 |
| c1-016: 71/7560、71/7561 | broad literal 第 4、第 5 | 单页两个不同 chunk 被挤出；没有相关性或互补标签 |
| c1-018: 82/9500；c1-019: 86/10556 | 各 broad literal 第 5 | 同页内容被跨页候选挤出；高页覆盖不证明质量更高 |
| c2-005: 94/11649；c2-012: 71/7589 | broad literal 第 2、第 3 | 双文档取舍与页覆盖造成丢失；无法仅凭多文档判断互补 |
| c3-001: 39/536、39/538 | broad literal 第 5、第 1 | 单页不同 chunk；第 1 名也只是 literal 的数据库排序 |
| c5-004: 65/6249 | broad literal 第 2 | 同页 ID 平局选择差异，ID 较小不代表质量更好 |
| c6-005: 71/7589 | broad literal 第 3 | 同一 chunk 在另一题中的独立引用；不能当成新的独立证据 |
| c6-007: 45/2426 | broad literal 第 3；A literal 第 1；B FTS 第 1 | 跨文档覆盖取舍，同时是锚点；锚点查询构造造成重复命中偏倚 |

原始历史答案有的声明未写 document ID；上表文档归属来自固定候选的相应 chunk。判断前后页定位一致性和真实来源正确仍需基于可信数据和人工抽查；历史回答与构造候选没有因果关系，因此不能认定这 12 项都是真实线上错误。

## 最小五维质量评价框架

以独立维度和缺失状态记录，不预设一个总分或最终权重。**硬约束先行，软信号只能提出假设，人工判断作为事实质量基准。**

1. **来源可信度：** 记录工具类型、调用 ID、受控查询引用、执行状态、实际路径、是否 fallback、精确读取是否由受控 handler 对请求 ID 做过校验。硬约束是受信任来源、chunk-document 归属可验证；来源可定位不表示论文权威、最新或主张正确。禁止仅凭 `retrieval_source=postgres_literal` 断定非融合或精确来源。
2. **定位完整性：** 必要字段、正数、页范围合法、内容非空；可信数据库来源可证明外键/查询匹配，但页范围有效不等于准确，应对原文/页映射做分层核验。追踪候选的内容指纹、冲突版本、截断/缺失状态；同 ID 不同载荷必须显式标冲突，不用弱文本覆盖已验证载荷。
3. **检索相关性：** 保留每个 `(call_id, retrieval_mode, query_ref)` 内的 rank、原 score、score kind、limit 及是否降级；literal 排序不得当作语义相关排序。只在相同模式、同一查询及已定义可比语义内讨论 score/rank；不同查询和 RRF/literal/FTS 不归一化假装可比。关键词命中或重复检索只是弱提示，不能证实语义支持。
4. **内容独立性：** 精确 hash 用于识别完全相同的文本；字符重叠、相邻区间是需验证的弱信号，保留方法/版本和缺失值。记录疑似截断、公式或表格残片，不将它们自动降权为无用。相似内容可能包含一个重要否定词或限定条件，冲突信息也必须保留。
5. **证据互补性：** 分开记录不同文档、页、片段区间和潜在重复；仅人工或经验证的独立方法可标注是否提供新事实、前提、限定条件、论证步骤或冲突。不同文档/页本身并非互补的充分条件；同页也可互补。

建议采用 `{value, status: observed|missing|not_applicable|unknown, provenance, scope, version}` 的内部观察记录，保留多个检索事件而非覆盖。硬约束失败与证据不足分开记录；对不可判断保留 `unknown`，禁止用 0 填充并参与排序。此模型仅供下一阶段设计，不是已实施规则。

## 零额外 SQL 优先的实施成本与风险

下表“Schema”指内部 Python 结构；公有 `AgentEvidence` / HTTP 响应不变是设计目标，不代表扩充公开字段可以兼容旧客户端。除特别说明，模型调用和 token 均为 0（记录不得加入模型消息）；无数据库迁移。

| 拟记录信号 | 内部 Schema | 额外 SQL | 模型/token | API / 快照 / 迁移影响与风险 |
|---|---|---|---|---|
| 调用 ID、工具类型、请求模式、query HMAC、结果 rank、状态、耗时 | 增加请求内旁路事件，关联原 ToolCall；ToolExecutionResult 当前无参数 | 0 | 0 / 0 | 公共 API 0；新增独立版本化评估 sidecar，旧冻结快照 0；无迁移。HMAC 使用受控密钥、避免生产日志正文；跨运行可关联性需明确设计。无绝对时间戳时不要伪造 |
| 每路 score 类型、原 rank、RRF 分路参与和降级 | 扩充内部旁路；需在 orchestrator 截断前接线，保留一对多来源 | 0 | 0 / 0 | 公共 API 0、旧快照 0、无迁移；默认关闭、上限记录数、Trace 异常不改变返回；额外 CPU/内存可测 |
| chunk 内容哈希、空白、字节重复、格式提示 | 内存旁路计算；内容本身已返回 | 0 | 0 / 0 | API 0、sidecar 新格式、无迁移；哈希仍可能泄漏，限制权限与保留时间；相似度是启发式、CPU 随候选数增长 |
| chunk_index、start/end_char、已有 document content_hash | 私有元数据，不扩 `AgentEvidence`；从已读取的 ORM/标题查询中带出 | 理论 0，但需验证不触发延迟加载或额外查询 | 0 / 0 | API 0、sidecar 新字段、无迁移；document hash 不是 chunk hash、可为 null；事务/并发一致性需要标明 |
| 校验数据库归属、页映射、相邻上下文 | 内部校验结果 | 若当前可信检索 SQL/handler 已证明归属可为 0；独立复核、页映射或上下文通常需要额外 SQL，批量计数并限额 | 0 / 0 | API 0、sidecar 新字段、无迁移；隔离级别和并发变更可能产生时点差异 |
| 可定位引用与页偏差 | 现有 audit 可用；记录 claim 级匹配、容差、支持及丢失 | 0（使用现有池）；与数据库或原文独立复核可能额外查询 | 0 / 0 | API 可保持不变；新增 sidecar 或新报告，不改冻结快照；记录解析漏检及仅文档声明，不能当事实支持 |
| 人工事实支持、互补、完整性 | 独立审核表及版本，标注人员、证据、状态 | 离线文本可为 0；追溯原文可能要查库/文件 | 人工 0 / 0；若采用模型辅助则需要额外调用与 token | API 0、新审核产物不覆盖 M6；无需迁移；人工成本、歧义、分歧和偏差必须保留 |

不通过扩展 `SearchResult` 公共字段或重写冻结结果来偷偷加入信息。若未来确需公开 API 字段或持久化索引，应另做兼容和迁移评估；本阶段不建议。

## 如何防止高召回掩盖错误引用

- 多指标并列报告：锚点微召回和题级全覆盖、每条引用可定位率、文档/chunk 精确归属、严格页码与默认 ±1 页分别报告；分母、无引用和解析失败另列。先报告绝对数量及每题变化，再报告聚合率。
- 用相同固定输入逐声明配对：同时列出旧支持→新不支持、旧不支持→新支持，不用净增益抵消损失；对单篇、多篇、同页多段、负样本、文档冲突分别分层。任何新增错归属或丢失已核实支持的引用均进入单独护栏，例外必须逐项人工确认，而不是靠召回提升抵消。
- 将“定位成功”“原文确有该引文”“该引用支持该事实”“回答完整、符合限制”分开；后两者需要独立的人审及分歧处理，标注 `uncertain` 保留在分母说明中。纯文档引用不能按 document+chunk 已验证报告。未被解析到的引用需单独抽检，避免解析遗漏造成虚高。
- 在固定历史文本对比中明确它与构造候选无因果联系；上线决策须使用来自同一数据库快照、同一输入和受控模型/代码版本的成对新运行。报告缺失和模型漂移，任何小样本结果只提供方向，不等同总体显著改善。

## 下一阶段的建议顺序与测试计划

1. 先固定信号字典、作用域、缺失语义与版本；建立仅评估侧、默认关闭的候选 sidecar，记录每次调用及每条候选的精确 provenance 和有限大小。覆盖显式模式、默认及 fallback、hybrid 部分失败、同 ID 多次命中、冲突载荷、超限/异常；确保录制关闭/开启结果、预算、响应和模型消息一致。
2. 用无数据库固定快照测试字段完整性、排序重建、同一查询 rank、RRF 多路来源、不可比 score 禁用、ID/页/内容一致性、空值、重复与近重复、同页互补、跨文档冲突、日志不含正文/密钥及 sidecar 隐私。不得从旧快照推造缺失遥测。
3. 在获准的隔离环境中对真实检索验证 SQL 次数、延迟和回退路径；如果仍有禁止数据库写入的约束，使用只读事务和既有固定数据，避免会写 `docurag_test` 的通用 fixture。核对 Trace 关闭/开启完全等价、无模式错误标记、RRF score/source 正确，并检查快照 hashes。
4. 设计盲态双人或仲裁抽样人审：分别判来源、定位、事实支持、限定条件和互补，不透露 A/B 方案；预先列明未知、冲突、抽样和分歧统计。先评估信号与人审是否一致，再讨论替换策略；不要用本次 12 条或锚点训练专属规则。
5. 只有在前述证据与护栏满足后，另行批准有限策略实验和真实模型验证；比较逐题退化、引用定位、人工事实支持、召回、资源和成本。当前选择规则与原有强制文档覆盖测试的冲突未解决，不应宣称 P1-1 验收通过。

## 本轮 Candidate Trace 最小实现记录

**验收状态：部分完成，尚不能宣称全部验收通过。** 默认关闭的旁路已接到工具返回、hybrid 融合和 Collector 结果；固定离线候选、mock Agent 检查通过。原有 Collector 策略仍有六项已知失败，完整 pytest 和真实 PostgreSQL SQL 计数对照本轮未运行；因此“原有测试不回归”“真实数据库零额外 SQL”和完整在线 API 端到端等价尚未被充分证明。

### 结构、字段及行为

- `app/evaluation/agent_quality/retrieval_trace.py` 新增 `CandidateTrace` 和 `TraceCollector.candidate_records()`，与既有 `RetrievalTrace` 分开存放，不改变原 `records()` 与 API schema。仅在 `TraceCollector(enabled=True)` 和绑定 context 下工作；不存候选正文、原始查询或模型 reasoning。`query_id` 对在线工具调用使用该调用的 `tool_call_id`，是本请求作用域内的查询标识，并非对查询内容的全局唯一标识；精确读取无查询时为 null。run/case ID 由评估调用方提供。现有 trace 的 `include_raw_query=True` 可单独显式启用原始查询，默认不启用。
- 每条 `tool_output` occurrence 记录 document/chunk/page、tool 名、来源、实际可辨别的 mode、调用内 1-based rank、原分数及类型；literal score 标 `literal_constant`，FTS 标 `fts_rank`，RRF 仅在实际融合事件可用时标 `rrf`。不能确定分数语义时 `raw_score` 和 `score_type` 同时设 null；不比较不同模式或不同查询的分数。精确读取无 rank/mode，`retrieval_source` 仍可为原结果中的 `postgres_literal`，用 `tool_name=get_evidence` 区分。
- hybrid 的 `SearchOrchestrator` 在启用 context 时接入既有 fusion sink，额外记录每路 `pre_fusion:keyword_literal` / `pre_fusion:keyword_fts` 候选及其原始 score/rank，然后独立记录融合后 `tool_output` RRF 分数。单路降级不冒充 RRF。调用级 fallback 事件为候选补 `implicit_literal_empty` 和实际 FTS 模式。由于 trace 自身失败被吞掉，如果某个融合或 fallback 事件缺失，不能补造融合或触发原因；此时相应字段为 null。
- `app/agent/evidence.py` 将原算法移动到内部函数，包装器执行同一算法并在成功返回后调用旁路。正常无 trace 时不创建候选事件；不改变原排序、10 条上限、返回值或异常。每条工具输出 occurrence 关联最终选择：`admitted`=该 occurrence 的 payload 被最终池使用；`deduplicated`=已有相同文档与 chunk；`replaced`=原搜索载荷被同 ID 成功精确读取取代；`exact_read_override`=精确读取取代先前搜索载荷；`rejected`=输入无效或不在最终池。原因只记录可从当前实现/最终结果确定的字段校验、容量/输入顺序、重复和精确覆盖，不声称语义质量。工具调用级和融合前事件为不同 stage；原始来源可有多条，不应按 chunk ID 折叠。
- 该动作是**最终选择的事后投影**，不是逐指令事件日志；历史 A/B 的原始运行未开启 Candidate Trace，不能恢复具体时刻的替换顺序。`ranked=False` 旧算法可能提前返回，后续 occurrence 在投影中标为容量或提前返回，不能声称它们曾被旧算法逐一评估。当前代码仅支持当前保守 Selector 的容量原因解释；若将来改算法，必须同步版本化原因实现，而不能沿用误导性标签。未知、异常或不可关联的信息保留 null，不构造质量结论。

### 先行失败与测试

实现前新增 `tests/test_p11_candidate_trace.py` 两项测试，旧代码均因缺少候选记录接口而失败；随后扩展覆盖调用内 rank、不同调用、literal/FTS/RRF 分类、fallback、重复来源、精确覆盖、缺失 score、关闭与故障、ContextVar 并发、mock Agent 行为及 hybrid 原始/融合路径。定向执行 Candidate Trace、既有 Trace、Collector、引用及 ResearchAgent 无数据库测试：**66 passed、6 warnings**。mock Agent 开关两侧的回答、工具输出、LLM/工具调用次数、token 统计及模型消息一致；模拟 fallback 的检索调用模式和次数一致。测试中没有真实模型调用和数据库连接。不能据此推断真实服务的绝对延迟或真实计费。

候选快照 63 题逐题在 trace 关闭/开启时的最终 `AgentEvidence` 列表（含顺序和内容）相等；记录 1,223 条 tool-output occurrence。保存的独立样例 `evaluation/results/p11-acceptance/candidate-trace-sample.json` 不含查询原文或正文。该文件中的 A/B/C 是针对已保存最终 ID 的离线投影：A admitted/deduplicated/rejected=609/187/427，B=609/233/381，C=609/187/427；不把 A/B 的投影声称为历史逐步决策。整个三组投影与对照共约 0.076 秒的单次观测含多种操作，不能解释为单次请求 trace 开销或线上基准。启用 trace 增加 CPU 和内存，且现有实现未设专门的事件上限；普通工具调用本身仍受预算和输出上限约束，评估批量运行应控制 collector 生命周期。

本轮重新运行之前已存在的覆盖规则测试，结果为 **6 failed、12 passed**，六项均为上一轮已报告的多样性/候选排列要求与保守策略的冲突，本次未修改这些断言或 Collector 策略。为遵循“不重新连接数据库”，未运行会连接或写入测试数据库的完整 pytest 和 PostgreSQL 集成测试；静态检查没有新增查询操作，mock fallback 证明该受控场景调用次数未增加，但**真实 PostgreSQL 零新增 SQL 尚未实测**。mock Agent 检查也不等于所有真实 HTTP 响应逐字对照：工具记录中的实测 `elapsed_ms` 本身会自然波动。

### 剩余限制与后续检查

1. 同一历史答案的 12 处定位损失可由已记录的候选来源与最终集合辅助分析，但 Trace 不能判断旧引用事实上正确、替代证据更相关或互补；历史运行缺少逐候选遥测，不能冒充原始轨迹。事实支持、正确引用、上下文完整及语义互补仍需要人工或经授权且验证的方法。
2. Trace 的 Collector 判定以事后观察最终 evidence 为基础；对缺失 ID 的畸形候选不产生候选事件，对状态非成功/被输出大小限制阻断的工具不产生候选行，仍可从原工具状态看见失败。不能把“候选事件完整”扩展到所有无效输入、历史未记录路径或 Trace 自身失败的情况。
3. 真实数据库应在用户允许连接时使用只读环境、SQLAlchemy cursor 计数及 fallback/hybrid/异常三组对照，验证零新增 SQL；还需运行原有完整测试并处理已知六项策略冲突。生成 mock/API 快照时须屏蔽非确定性的耗时字段再判语义等价，并独立报告耗时差异。
4. 复核冻结文件：候选快照 `9f12ea2bb58ef44d71906728108b969d10529edd927b425e0d37790b353f8d13`，题集 `bcea2a7973b84b9ba71fbb0dd2a638c9ccefdf0c87bd8f220ab6b4cd5fd75d36`，M6-B `00ed2cdbac5a3314ff38a921066a9a5f14d2ac5453d5346717595de61aff9d09`，M6-C manifest `8861ace58903d175e4f278fc0d015dd3337ed1e523e6e5ee45b294770a36b6f0`，与本轮前记录一致。已有大量工作区改动为前序工作；本轮只涉及 Trace 接线、对应测试、文档和新的独立样例。没有调用真实模型、修改冻结结果、部署、提交或推送。
