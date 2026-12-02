# P1-1 第一阶段：65% 目标与成对实验准备

## 结论

第一阶段目标为同一 90 题、118 个锚点的 Agent Evidence Recall **至少 77/118 = 65.25%**；第二阶段 89/118 = 75.42% 仅为探索目标。M6-C 的 64/118 = 54.2% 是冻结历史背景，不是本轮实测结果。本轮 mock 单变量验证通过，但 **尚不具备执行正式真实模型 A/B 的条件**：六项现有测试仍失败，候选级人工质量标注未完成，完整 A/B 付费运行器与可验证的实时预算、异常停止和 SQL 记录未准备就绪，语料/模型实际版本和数值成本护栏尚未冻结。

## 六项 Collector 契约处置建议：均待明确批准

当前 `_collect_evidence` 读取候选并去重，普通搜索按输入顺序保留；成功精确读取优先（容量最多 10，超过 10 条精确读取仍有取舍）。读取后续候选与将其纳入结果不同；相同输入确定性与任意置换不变性不同；不同文档仅是覆盖信号，不能证明相关或互补。**本轮未调整算法或原测试；以下仅为建议，须在人工审核后逐条批准。**

| 原失败测试 | 原断言 / 当前状态 | 建议的新验收依据（尚未实施） |
|---|---|---|
| `test_candidate_order_permutation_is_deterministic` | 重排后完整输出相同；当前按输入顺序，失败 | 保留相同输入确定性的硬断言；对不同检索排序的置换单列行为测试，不把有意义的 rank 重排宣称无影响。若将来产品明确无序候选语义，才要求置换不变。 |
| `test_multi_document_coverage` | 三文档都须入池；池满后第三文档不能挤入 | 跨论文覆盖仍作为必要风险/逐题指标。用已人审的两文档相关、互补证据及明确容量压力测试必要替换；未知质量的新文档不能自动视作更优。 |
| `test_no_early_return_all_results_participate` | 要求后续文档必入池；当前读取但不保留 | 分别测试遍历后续有效/无效候选与最终选择：后续成功精确读取可被收集；普通未知质量不能仅因较晚出现而替换。通过 Candidate Trace 或受控迭代器观测读取，不能以是否入选推断提前返回。 |
| `test_pool_full_later_result_target_enters` | 满池后另一文档候选必入池 | 在人工标明现池存在无关项、后续项支持问题核心事实且替换策略已经获批时，测试必要证据保留；标注缺失时不擅自宣称“更优”。 |
| `test_pool_full_rejects_low_value_same_page_chunk` | 同页大量候选被视作低价值，跨文档目标必入池 | 将真实重复、同页互补、跨文档互补分别标注；仅在可信标签/明确的通用规则支持时测试替换，保留不丢弃互补内容的护栏。 |
| `test_collector_replaces_same_page_redundancy_with_new_document` | 10 条同页后要求新增文档出现 | 区分真正重复与同页独立事实；以已审核的跨文档必需证据设计容量样本，替换后同时检查引用归属和旧支持事实保留。 |

精确读取优先只说明来源验证更强，不证明该片段一定与问题相关；跨文档必要证据可能被当前策略遗漏。正式更换任何旧断言前，需用户批准具体差异及不减弱的产品级覆盖/引用护栏。

## 人工质量标注样本

独立文件 `evaluation/results/p11-phase1/candidate-human-review-template.csv` 包含 6 道既有样本题的 30 条候选：A-only 9、B-only 9、A/B 均有 12；从既有固定候选快照和 A/B 选择集合选取，文件 SHA256 `91b0df8b0a9f4289a032a137ef9ecaac9819ceb71abe166c48743b513d0924b0`。各候选的 relevance、fact_support、complementarity、citation_source 全为 `not_evaluated`，审核状态均为 `unreviewed`。现有冻结人审的整题 `claim_support` 等只作为历史上下文复制，不能转用作候选质量标签。

这是一份**待人工标注模板，不是已经有人工质量标签的训练集**。须由人结合完整题目、候选及上下文，分别标注支持/不支持/不确定、互补/重复/不确定及来源核实，并记录审核者、理由与分歧；不确定不能当作通过。样本有意富集 A/B 差异及锚点构造输入，非随机、不能估计总体质量。拒答题 `c4-001`、`c4-008` 已在既有 8 题冒烟清单中，但该候选快照无这两题候选，本模板未伪造相应 Chunk；需独立合法获取候选后再纳入人工审核。该模板不是修改 90 题、锚点或历史人审。

## fallback 非付费单变量测试

`tests/test_p11_phase1_fallback.py` 使用 `docurag_test` 的外层事务与回滚，构造受控句子与固定关键词查询 `gamma alpha`，不使用评估锚点构造生产查询。控制组在测试进程中按 HEAD 旧 handler 的一次 `service.search_chunks` 调用执行；处理组使用当前 helper；其余代码、Collector、mock LLM 消息、问题、语料和预算相同。结果：A literal 空，B fallback 命中同一受控 chunk；两组均 completed、工具调用 1、mock LLM 调用 2、mock token 7、固定回答一致。SQLAlchemy cursor 次数 A=1、B=3；fallback trace 记录额外 2 次 SQL 和一次实测 6.433ms（单次观测，不是 P95），Candidate Trace 的 call_id、chunk、FTS mode、fallback reason 对应。`test_p11_phase1_fallback.py` **6 passed**。

显式 literal 和 FTS 空结果各只运行指定路径、不触发 fallback；显式 hybrid 使用自身融合路径，不进入隐式 fallback helper。隐式 literal 空且 FTS 仍空时最多各查询一次；受控预算上限达到后下次工具调用返回 `limit_exceeded`，不因内部 FTS 而多计或绕过已定义的“模型工具调用”预算。代码和构造测试确认 `fts_or_enabled=False` 默认，生产 `SearchService(db)` 未启用 OR；现有 `AgentEvidence` 公共字段及容量没有改变。原有 `test_p11c_acceptance.py` 的 trace 开关 SQL 对照再次运行，10 项合计通过。

这证明固定查询序列下机制工作，不证明自然语言模型会省略 mode、会提出有效查询或 90 题 Recall 提升；explicit mode 由模型自行选择。mock 仅产生预设文本，不能评价语义、引用或付费 token 成本。

## A/B 可行性与固定项目

A：当前一致的应用、Collector、预算、Prompt、trace 和评估器上，将隐式 literal 空结果处理替换为一次原有 literal 单路检索；显式模式与 B 一样。B：当前隐式 literal 空结果一次 AND-FTS fallback。每题同一问题按预先固定交错顺序 `AB/BA` 运行，记录随机化种子、请求时间、模型服务响应版本、语料和配置指纹；A/B 共用同一静态数据库快照与评估口径。即使模型服务版本无法 pin，也应在短时间窗口交错，记录返回元数据与不可控因素，不把历史 M6-C 的一次运行当严格对照。

`git show HEAD:app/agent/paper_tools.py` 在仓库 HEAD `20ce209` 中确有无 fallback 的旧单次调用（文件 SHA256 `e848cbb3fb92c3837ad4a371bf8c0f731fe464ac072c23a76c66ddaa5a469ca7`）；测试的 A 使用同样的调用形式。但 M6-B/M6-C 工作区包含当时未提交改动，HEAD 不能作为完整历史工作区证明。正式单变量对照应从**同一当前代码版本**构建 A/B，明确只替换这一调用，并以测试与文件哈希验证差异；不要整仓回滚，也不改历史快照。

非付费预检命令：

```bash
python3 -B -m scripts.p11_phase1_pair_preflight
APP_ENV=test AUTH_ENABLED=false ENV_FILE=.env.test LLM_PROVIDER=mock \
  .venv/bin/python -m pytest -q -s tests/test_p11_phase1_fallback.py --disable-warnings
```

预检核对了题集文件、M6-B 快照、M6-C manifest 哈希、90 题/118 锚点/全部 query 和 HEAD 旧路径；当前工作区四个评估指标模块哈希与 M6 manifest 一致。它**不连库、不核实语料或模型版本，也不产生真实付费 A/B 运行器**。正式运行前还须固定实际数据库一致性快照及完整语料指纹、provider 返回的模型/接口版本或记录别名漂移、Python 依赖和源代码/Prompt 哈希、trace 配置、人工审核版本、指标代码 hash；固定 `AGENT_MAX_TOOL_CALLS=10`、`AGENT_MAX_LLM_CALLS=8`、`max_evidence=10`、FTS OR off 与同一 token 设置。版本不满足需停止，不能悄悄修改分母或用历史结果代替 A。

## 护栏与指标冻结状态

以下**原则与口径冻结为本阶段建议协议**；无人工标签的指标必须为 `not_evaluated`，不能标通过。任何已确认严重错引、来源错配或 `must_not` 违反均单列阻断，不能靠其他题召回净增抵消：

- 每题及总体分别计算 Evidence Recall；正式处理组需达 77/118，同时给出 A/B 配对差、每题锚点增减、完整未命中列表。不同评估批次不能混用分母。
- 按原指标版本计算 Citation Validity（总支持声明/总声明）并列出逐声明 A→B 的新增/失去定位、无引用、页码偏移及来源错配。冻结较严格原则：成对总体 Citation Validity 不低于 A；个别定位损失须人审，不得被总体净增掩盖。定位成功不等于事实支持；人工确认严重错引为 0 是独立硬护栏。
- 逐题人工标注无关候选比例（分母为实际证据数）、`must_not`、回答完整性、正确/错误拒答；记录不适用、未知、分歧与覆盖率。没有审核时均为 `not_evaluated`；历史答案人审不能直接用于新答案或候选。
- 输出每题 `forced_answer`、LLM 请求/重试次数、模型工具调用、SQL cursor/SELECT 分口径、输入/输出 token、费用实际账单及估算、延迟；报告均值与 nearest-rank P95、逐题退化及失败。额外 SQL 是成本信号，不能隐藏在一次工具调用里。
- 不以其他指标补偿严重错引、违反约束或工程失败。冻结基线波动测量方法：正式对照前，在相同环境对 A 进行独立重复测量并记录样本、热身及顺序；以配对差、P95 波动和预先定义的费用预算提出数值阈值，经审批冻结后才能开展正式 A/B。现无同环境真实模型重复基线，所以 P95、Token、费用的数值上限**未确定，护栏尚未完全冻结**；不得以 mock 时延或历史单次数据虚构阈值。

## 将来付费命令、预算与停止条件

当前运行器 `scripts.run_agent_quality_evaluation` 不能在相同运行中选择 A/B 并逐题交错；其预算守卫在每题结束后判断，单题/重试可超限，发生工程异常也会记录后继续；现有快照还未完整接入逐题 SQL。**因此目前没有可安全运行的正式配对付费命令。** 以下是现有入口的 B 组冒烟命令草案，仅供在补齐 fail-fast、实时预算/SQL、冻结价格和得到单独授权后改造使用；它本身既不是 A/B，也不满足硬预算停止，不能执行来替代成对实验：

```bash
# 须先由授权环境安全配置 DEEPSEEK_API_KEY；不要把密钥写入 shell 历史。
# 以下价格是运行前经人工核实的人民币/百万 token 参数，不能使用旧历史单价冒充现价。
: "${P11_INPUT_CNY_PER_MILLION:?先核实账户输入价格}"
: "${P11_OUTPUT_CNY_PER_MILLION:?先核实账户输出价格}"
LLM_PROVIDER=deepseek DEEPSEEK_MODEL=deepseek-flash \
AGENT_MAX_TOOL_CALLS=10 AGENT_MAX_LLM_CALLS=8 AGENT_MAX_TOTAL_TOKENS=60000 \
.venv/bin/python -m scripts.run_agent_quality_evaluation \
  --dataset evaluation/results/p11-acceptance/smoke_subset.json \
  --output-dir evaluation/results/p11-phase1 \
  --enable-paid-call --provider deepseek --model deepseek-flash \
  --max-questions 8 --budget-tokens 150000 --budget-llm-calls 48 \
  --budget-cost-cny 1 --price-input-cny-per-1m "$P11_INPUT_CNY_PER_MILLION" \
  --price-output-cny-per-1m "$P11_OUTPUT_CNY_PER_MILLION" --delay-seconds 1
```

建议任何未来 8 题试点先以 ¥1 **估算阈值**作为审批讨论上限；当前 CLI 是题后估算，实际账单可能超出、重试和强制收尾也须计入，不能称为可执行硬限额或承诺。任何模型/语料/锚点/代码版本不符、trace 或 SQL 采集失效、首个工程错误、预算预留不足、确认严重错引或违反 `must_not` 时停止；缺少自动 fail-fast 或预留机制时不得启动。正式 90 题 A/B 的实际预算要根据获批的小样本成本和阈值另行审批。

## 检查结论

本轮全量 pytest：**985 passed、6 failed、6 warnings**，失败均为上表未修改的旧策略断言。冻结输入 SHA256 与 M6 记录一致。没有执行真实付费模型、改排序/预算、启用 OR、改历史快照、部署、提交或推送。下一步是人工完成候选质量标注并审批六项测试契约处置，完成可验证的双组执行与停止机制，收集同环境波动并冻结数值护栏；这之前不得宣称可以开始正式真实模型对照。
