# DocuRAG P1-1 / B-2：FTS OR 实验准备（第一批交付）

日期：2026-11-25　状态：**第一批完成，等待用户批准 WSL 数据库实验**

本批严格按 Step 1 → Step 2 → Step 3 三个独立步骤推进，全程**未连接数据库**
（数据库相关测试由用户在 WSL 执行）、**未调用付费模型**、**未修改 P0-4 冻结
基线或 B-0 实跑原始数据**、**未提交未推送**（HEAD 仍 `20ce209`）。

> 核心诚实边界：**本批没有任何 Treatment 实测数据，不得宣称召回率提升。**
> 所有 Recovery / Recall / 护栏数字均来自冻结的 B-0 Control（2026-11-24，
> 1062 行）。B-2 只是把「可做受控对照」的代码、测试、命令准备好。

---

## 1. Step 1：评估工具产物缺陷修复（已单独报告）

### 缺陷（B-0 分析阶段发现，本批修复）
| # | 缺陷 | 根因 |
|---|---|---|
| ① | `report.json` 组级 `status` 恒为 `awaiting_benchmark_data`，与 mode 级 `measured` 矛盾 | `build_report()` 只更新 mode 级 |
| ② | `--from-rows` 覆盖实跑 `.manifest.json` | `write_outputs()` 无条件写 manifest |
| ③ | 离线重算与实跑共用同一 `run_id` / 输出 stem | 无派生机制 |

### 先行失败测试 → 最小修复
- 新增 `tests/test_b0_artifact_integrity.py`（12 测试）。修复前取证 **7 FAIL / 0 ERROR**，
  逐条对应缺陷①②③；另 1 个 FAIL 是测试自身浮点比较问题：历史 report 由 WSL 3.11
  生成、托管 venv 3.13 复算，`sum()` 补偿求和使 `irrelevant_result_ratio` 差 2e-17
  （可复现的跨版本尾数，非产品缺陷），已改为 12 位小数容差。
- 修复（**不改任何 SQL 检索语义、不回写历史产物**）：
  1. `b0_report.build_report()`：组内 3 个 mode 全 `measured` 才把组级 status 推进为
     `measured`；部分/无数据保持 awaiting（不误标）。
  2. `run_b0_retrieval_benchmark.py`：新增 `recompute_run_id()`（`-recompute` 后缀、
     幂等）；`write_outputs(from_rows=True)` 改写独立 `.recompute.json` sidecar、
     **绝不写 `.manifest.json`**；CLI `--from-rows` 自动派生独立 stem。

### Step 1 验收（单独）
- 修复后 `12/12` 转绿；隔离单测 43 全绿、`pytest --noconftest` 回归 67 passed、
  7 文件静态编译 0 错；冻结快照 `00ed2cdbac5a3314…` 未变、8 个冻结/历史产物哈希记录。
- **诚实边界**：历史 `agent_quality_b0_20261124-wsl1.manifest.json` 仍是 B-0 时被
  覆盖的 recompute 版（`from_rows_recompute=True / read_only_enforced=False`）——它属
  "已生成的原始数据"，按要求**不回改**；其"实跑只读守卫审计记录丢失"仍成立，
  修复保证的是**未来**不再发生。

---

## 2. Step 2：FTS OR 设计及修改文件

### 实现前核查（不凭假设）
| 核查项 | 结论 |
|---|---|
| Repository 接口 | `ChunkSearchRepository.search(query, *, mode, document_id, limit)`，`__init__(db)` |
| 现有 FTS SQL | `to_tsvector(:p, content) @@ websearch_to_tsquery(:p, :query)`，参数全绑定，AND 语义 |
| 索引定义 | 迁移 `e43972c76294`：`ix_chunks_content_fts USING GIN (to_tsvector('simple'::regconfig, content))` |
| 索引可用性 | `@@` **左侧表达式逐字不变**，仅右侧 tsquery 由 AND 换 OR → 表达式索引仍为可用候选 |
| config | `get_settings()` 带 `lru_cache`，环境变量开关不可靠 → 用**显式构造参数** |
| 装配点 | `SearchService(db)` → `ChunkSearchRepository(db)`；全部现有调用不传新参 |

### 修改文件清单
| 文件 | 类型 | 改动 |
|---|---|---|
| `app/services/fts_query.py` | **新增** | 纯 stdlib OR tsquery 构造（不 import ORM/DB） |
| `app/services/chunk_search_repository.py` | 修改 | `__init__` 加 `fts_or_enabled=False`；FTS 分支开启时用 OR |
| `app/services/search_service.py` | 修改 | `__init__` 加 `fts_or_enabled=False`，透传给 Repository |
| `scripts/run_b0_retrieval_benchmark.py` | 修改 | `--fts-or` CLI、语料指纹采集、`manifest.experiment` 记录 |
| `scripts/b0_compare_control_treatment.py` | **新增** | 冻结护栏 + Control/Treatment 对照（纯读文件） |

### OR 构造要求逐条落实（任务书 8 条）
1. **特殊字符 / tsquery 操作符**：词法切分只保留 `[a-z0-9]+` 或 CJK `[一-鿿]+`，
   `| & ! ( ) : * <-> ' " \ ; --` 全部作为分隔符丢弃，不可能进入 tsquery。
2. **去空项**：逐项校验，空项不进入 terms。
3. **确定性去重**：`dict.fromkeys` 保序去重，同一输入恒定输出。
4. **可审计**：`FtsOrQuery` 保留 `raw_query / terms / expression / rule_version /
   truncated / reason`，`expression == " | ".join(f"'{t}'" for t in terms)` 可唯一复现。
5. **参数绑定**：`func.to_tsquery("simple", plan.tsquery_argument)`，`expression` 是
   绑定参数值（编译后为 `:to_tsquery_2`），从不拼接 SQL 字符串。
6. **安全退化**：空 / 全无效字符 → `valid=False` + 明确 `reason`，Repository 退回原
   `websearch_to_tsquery`（AND），`@@` 条件始终存在。
7. **不放大**：无有效词项时退化到 AND，不产生空 tsquery / 匹配一切 / `:*` 前缀通配；
   超长输入 3 重有界（query 512 字符、词项 64 字符、最多 16 词，`truncated=True`）。
8. **索引**：左侧 `to_tsvector('simple', content)` 不变（编译证据见 §5），DB 侧
   EXPLAIN 由 `test_b2_fts_or_db.py` 观察（小表允许 Seq Scan，不强制 Bitmap Scan）。

**第一轮只改 AND→OR 布尔关系**：不引入覆盖度排序、停用词策略、加权规则；
`ts_rank` 打分、`ORDER BY`（score DESC, document_id, chunk_index, id）、`limit`、
literal 分支、API 返回结构（`ChunkSearchHit` 字段集）、Agent 工具预算/证据池/Prompt
全部不动。**未增加任何数据库迁移**。

### 语义风险处置（任务书"如发现不可接受风险应停止"）
已评估并判定**简单 OR 化无不可接受的安全/语义风险**，未扩展成复杂重构：
- 安全风险由「词项白名单 + 参数绑定 + 无效退化 + 无全表放大」闭合；
- 语义风险（OR 可能拉高无关结果比例、拉低 B/fts 精度）是**实验待测对象**，
  已用冻结护栏（§4）+ 默认关闭 + 独立 run_id + 可一键回滚约束，不是"停止"理由；
- 已知边界：`simple` 配置对中文不做分词，OR 化主要面向英文术语，中英文混合只保证
  语法安全/有界/不报错，不承诺中文命中效果（DB 测试观察）。

---

## 3. 先行失败测试证据（测试先行）

| 批次 | 测试文件 | 取证结果（实现前） |
|---|---|---|
| FTS OR 隔离 | `tests/test_b2_fts_or.py`（27 测试） | **27 ERROR**：`No module named 'app.services.fts_query'`（11）、`unexpected keyword argument 'fts_or_enabled'`（12）、`KeyError/AttributeError`（4） |
| 对照准备 | `tests/test_b2_control_treatment.py`（11 测试） | **1 FAIL + 7 ERROR**（3 护栏通过）：`b0_compare_control_treatment` 不存在 ×4、`collect_corpus_fingerprint` 不存在 ×2、`run_against_database` 缺 `fts_or_enabled` ×2 |
| 真实 DB | `tests/test_b2_fts_or_db.py` | 本批**不运行**（无 DB），编译通过，交用户在 WSL 执行 |

全部失败均为**预期的接口缺失**，无一条为测试逻辑错误。

---

## 4. 实现后测试结果

| 验收项 | 结果 |
|---|---|
| Step 1 单测 `test_b0_artifact_integrity` | 12/12 绿 |
| FTS OR 隔离 `test_b2_fts_or` | **27/27 绿** |
| 对照准备 `test_b2_control_treatment` | **11/11 绿** |
| 隔离 unittest 合计（含既有 31 B-0） | **81 / 0 fail / 0 error** |
| `pytest --noconftest` 回归（既有 ToolExecutor/Orchestrator + 全部新测试） | **105 passed, 2 subtests** |
| 静态编译（14 个新增/改动文件） | **0 error** |
| 冻结/历史产物字节哈希（8 个，与 Step 1 基线逐项比对） | **全部一致**，`ALL_FROZEN_UNCHANGED=True` |
| 比较脚本 awaiting 分支 | `status=awaiting_treatment_data / claim=False / 无 metrics_table / corpus=unverified` |
| 语料指纹 SQL 双层只读守卫 | `guard_write_statement` + `assert_read_only_statement` 均放行 |
| git | 89 文件全未提交，HEAD `20ce209`，6 个 B-2 新文件 untracked |

**隔离测试与真实数据库测试分别报告**：本批隔离测试全部实跑；DB 测试
（`test_b2_fts_or_db.py`）**未运行**，命令见 §6，结果待用户回传。

---

## 5. 默认关闭时行为一致性证据（交付要求 5）

用「改动前探针编译 SQL」与「改动后 `fts_or_enabled=False` 编译 SQL」空白归一化逐行对比：

- **BYTE-EQUIVALENT after whitespace normalization = True**：
  二者均为 `... ts_rank(to_tsvector(:to_tsvector_1, chunks.content), websearch_to_tsquery(:websearch_to_tsquery_1, :websearch_to_tsquery_2)) ... @@ ... ORDER BY ts_rank(...) DESC, chunks.document_id, chunks.chunk_index, chunks.id ... LIMIT :param_1`。
- `uses_websearch_and (AND kept) = True`、`no standalone to_tsquery = True`；
  `default == explicit False`（SQL 与 params 均相等）；
  **literal 分支 off/on 逐字节相同**。
- OR 开启时：`only-boolean-relation-changed (skeleton equal) = True`（归一化掉 tsquery
  函数名/占位符后 SQL 骨架完全一致）、`index_left_unchanged = True`、`has_@@ = True`、
  `or_expr_is_bound_param = True`（`"'graph' | 'neural'"` 在 params 里、不在 SQL 文本里）。
- 审计关系样例：`Graph Neural Networks → terms=('graph','neural','networks') →
  expr="'graph' | 'neural' | 'networks'"`；`a|b & c! (d): 'e' → ('a','b','c','d','e')`；
  `动态 graph 神经网络 → ('动态','graph','神经网络')`；空/全符号 → `valid=False`。

---

## 6. WSL 可复制的数据库测试命令

> 以下由**用户在 WSL** 执行；`docurag_dev` 全程只读，写入型测试只走 `docurag_test`。
> 项目根执行；必须用项目 `.venv` 解释器。

```bash
cd ~/projects/docurag

# (1) B-2 真实 PG 行为测试（docurag_test，自建受控语料、结束回滚）
.venv/bin/python -m scripts.run_tests -q --tb=short tests/test_b2_fts_or_db.py

# (2) B-0 既有 DB 回归（确认 OR 开关未破坏原检索链路）
.venv/bin/python -m scripts.run_tests -q --tb=short tests/test_b0_retrieval_db.py

# (3) 既有 chunk / search 服务回归（含默认关闭行为）
.venv/bin/python -m scripts.run_tests -q --tb=short \
    tests/test_chunk_search_repository.py tests/test_search_service.py

# (4) 全部隔离单测（不连库，WSL 侧复核）
.venv/bin/python -m unittest \
    tests.test_b0_retrieval_trace tests.test_b0_queries \
    tests.test_b0_artifact_integrity tests.test_b2_fts_or \
    tests.test_b2_control_treatment -v
```

---

## 7. Treatment 正式基准执行命令（**需用户批准后才执行**）

> Control = 复用冻结的 `agent_quality_b0_20261124-wsl1.rows.json`（1062 行），**不重跑**。
> Treatment = 同一查询集 / 同一语料 / 同一 top-k，唯一变量 `--fts-or`，**独立 run-id**。

```bash
cd ~/projects/docurag

# (T1) 正式 Treatment：开启 FTS OR，独立 run-id（绝不覆盖 Control 产物）
# 产物文件名 = agent_quality_b0_<run-id>.{rows,report,manifest}.json
.venv/bin/python -m scripts.run_b0_retrieval_benchmark \
    --run-id b2-treatment-wsl1 --fts-or

# (T2) 对照比较（Treatment 后；纯读文件，不连库、不调模型）
.venv/bin/python -m scripts.b0_compare_control_treatment \
    --control-rows evaluation/results/agent_quality_b0_20261124-wsl1.rows.json \
    --treatment-rows evaluation/results/agent_quality_b0_b2-treatment-wsl1.rows.json \
    --control-manifest evaluation/results/agent_quality_b0_20261124-wsl1.manifest.json \
    --treatment-manifest evaluation/results/agent_quality_b0_b2-treatment-wsl1.manifest.json \
    --out evaluation/results/agent_quality_b2_comparison.json
```

**必须固定的项**：数据集 `080d38b4…`、查询集 `566379ee…`（b0-v1 / 354 条）、
文档范围（`document_id` 固定为锚点所属文档）、语料版本、top-k 5/10/20、
candidate_limit=20、RRF k=60、mode 集合、measurement（rows.json 逐行）全部不变；
manifest 的 `experiment.fts_or_enabled` 区分 Control(false) / Treatment(true)。

### 同语料对照的诚实边界（**重要**）
Control 冻结产物（2026-11-24）的 manifest **没有语料指纹字段**（当时工具未采集），
且已被 `--from-rows` 覆盖过。因此 `corpus_verdict()` 明确判 **`unverified`**：
**历史产物无法机器证明 Control/Treatment 严格同语料，不得称为严格同语料对照。**
- 本批新增 `collect_corpus_fingerprint()`（只读：`parsed_documents / total_chunks /
  content_md5`），Treatment 实跑会写入 `experiment.corpus_fingerprint` 并打印
  `corpus_fp`；用户可据此与 Control 时期的已知规模（106 doc / 18219 chunks）人工核对。
- 只有**双方 manifest 都带相同 fingerprint** 才判 `match`；不同则 `mismatch`；
  Control 缺失则 `unverified`。这是刻意的保守判定，不假装成立。

---

## 8. 实验前冻结的护栏（`GUARDRAILS`，先定后跑）

写死在 `b0_compare_control_treatment.py`，由 `test_guardrails_are_frozen_constants` 钉死：

| 护栏 | 阈值 |
|---|---|
| B/fts Recall@5 不低于 | `0.9153` |
| 无关结果比例上升不超过（绝对比例） | `0.10` |
| P95 延迟不超过原来的 | `2.0×` |
| A/literal Recall@5 保持 | `1.0000` |
| A/hybrid Recall@5 保持 | `1.0000` |

**验收口径**：A/B/C × literal/fts/hybrid 逐格报告 Recall@5/10/20、Candidate Hit
Rate、空结果率、无关结果比例、P50/P95、SQL 次数、目标 chunk 排名分布；
**重点评价 B/C，不用 A 组代替真实查询能力**；**C 组必须显式报告实际 R@5/10/20**；
候选数量增加 / 空结果率下降**不能单独构成成功**，比较结果 `agent_quality_claim` 恒
为 `False`。任一护栏破线即关闭 `--fts-or` 回滚（默认关闭，零成本）。

---

## 9. 可能存在的回归风险

| 风险 | 说明 / 缓解 |
|---|---|
| **精度回退** | OR 放宽后无关 chunk 进入候选，`irrelevant_result_ratio` 上升、B/fts Recall@5 可能跌破 0.9153 → 护栏 + 一键关闭 |
| **延迟上升** | OR 命中更多候选，`ts_rank` 计算量增、P95 可能 >2× → 护栏；GIN 表达式索引左侧不变，不做全表扫描 |
| **C 组仍可能 R@5=0** | C 组是题干元词，OR 化后返回候选但目标 chunk 未必进 top-5；**Recall 提升幅度未知，不得预先承诺** |
| **中文效果** | `simple` 配置对中文不分词，OR 主要面向英文术语；中英文混合只保证安全/有界，命中效果待 DB 测试观察 |
| **hybrid 一致性** | OR 只作用于 FTS 单路；hybrid 的 fts 子路由同一 `SearchService` 承载（隔离测试已验证共享），真实 RRF 结果待 DB 测试 |
| **语料漂移** | Control 无语料指纹，`corpus_verdict=unverified`；若 `docurag_dev` 自 11-24 有导入/删除，对照不成立 → 比较脚本明确禁止称"严格同语料" |
| **两种 Recall 混淆** | 本基准是 PostgreSQL Retrieval Recall，与 M6-B `0.542`（Agent Collected Evidence Recall）分母不同，**禁止混用** |
| **离线基准边界** | 不调用 LLM、不经过 Agent 工具预算/证据池，不能据此宣称完整 Agent 质量提升 |

---

## 10. 本批改动文件总览（全部未提交未推送）

**新增（7）**：`app/services/fts_query.py`、`scripts/b0_compare_control_treatment.py`、
`tests/test_b0_artifact_integrity.py`、`tests/test_b2_fts_or.py`、
`tests/test_b2_fts_or_db.py`、`tests/test_b2_control_treatment.py`、
`docs/p1-1-b2-fts-or-delivery.md`（本文件）。

**修改（4）**：`app/services/chunk_search_repository.py`、`app/services/search_service.py`、
`scripts/run_b0_retrieval_benchmark.py`（Step 1 + `--fts-or`）、
`app/evaluation/agent_quality/b0_report.py`（Step 1 组级 status 修复）。

**第一批到此停止，等待用户批准 WSL 数据库实验。**
