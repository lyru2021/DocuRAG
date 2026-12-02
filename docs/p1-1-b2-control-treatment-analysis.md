# P1-1 / B-2：Control–Treatment 正式对照分析（2026-11-25）

> **本轮定位**：WSL 已完成 B-2 Treatment 全量数据库基准（1062/1062 行）与 DB 测试（18 passed）。
> 本文只做**只读结果分析**：读取两次实跑产物、核对一致性、独立复算、逐条判定实验前冻结的护栏。
> **未改代码、未连库、未调模型、未动 P0-4 冻结产物与 B-0 实跑原始数据、未提交未推送。**
> 本文是本轮**唯一新增文件**。完成后停止，等待用户确认。

- Control：`evaluation/results/agent_quality_b0_20261124-wsl1.{rows,report,manifest}.json`（2026-11-24 冻结，AND）
- Treatment：`evaluation/results/agent_quality_b0_b2-treatment-wsl1.{rows,report,manifest}.json`（2026-11-25，`--fts-or`）
- 分析脚本：`C:/Users/Administrator/AppData/Local/Temp/b2_analyze.py`（临时，纯只读；输出 `b2_analyze_output.txt`）
- 判定器：`scripts/b0_compare_control_treatment.py` 的 `compare()` / `GUARDRAILS`（**实验前冻结，未随结果调整**）

---

## 1. 产物一致性与 Step 1 修复有效性

| 项 | Control | Treatment | 结论 |
|---|---|---|---|
| rows 行数 | 1062 | 1062 | = 354 查询 × 3 模式 |
| (group,mode) 行数 | 各 118 | 各 118 | 9 个 block 完全对齐 |
| error_type | 全 None（0 错） | 全 None（0 错） | 无工程失败 |
| pool_full | 全 False | 全 False | 证据池未截断 |
| sql_queries 合计 | 1416 | 1416 | OR 只改 tsquery 布尔关系，不增加语句 |
| query_set_sha256 | `566379ee…` | `566379ee…` | 与查询集文件一致 |
| dataset_sha256 | `080d38b4…` | `080d38b4…` | 与查询集文件一致 |
| m6b_snapshot | `00ed2cdbac5a3314…` | `00ed2cdbac5a3314…` | 均未修改 |
| **组级 status** | A/B/C 全 `awaiting_benchmark_data` | A/B/C 全 `measured` | **Step 1 缺陷①修复生效** |
| manifest `from_rows_recompute` | `true`（历史被覆盖，只读审计丢失） | `false`（真实跑） | **Step 1 缺陷②③修复生效** |
| manifest 只读守卫 | `false/false` | `true/true` | Treatment 两层守卫均启用 |
| manifest `experiment` | ABSENT | `fts_or_enabled=true` + 语料指纹 | 开关与指纹已记录 |

**独立复算校验**：从两份 `rows.json` 逐行复算 27 项 Recall（9 block × @5/@10/@20），与各自 `report.json`
**逐项相等（mismatch=0）**；`compare()` 用两种口径（A=直接用 WSL report.json；B=当前代码从 rows 重建）
跑出的护栏 status **完全一致**（见 §3），说明判定不受 Python 3.11/3.13 `sum()` 补偿求和尾数差异影响。

> 历史 Control `manifest.json` 仍是 B-0 期被 `--from-rows` 覆盖的 recompute 版，属"已生成的 B-0 实跑原始数据"，按任务要求**未回改**；其"实跑只读守卫审计记录丢失"的历史事实仍成立。

---

## 2. 完整对照表：A/B/C × literal/fts/hybrid

格式 `Control → Treatment (Δ)`；`Δ` 为 Treatment − Control。A 组是**锚点原文上界，不是真实用户查询能力**，单独成表。

### 2.1 A 组（上界）

| 模式 | R@5 | R@10 | R@20 | cand命中 | 空结果 | 无关比 | P50(ms) | P95(ms) | SQL | rank中位 |
|---|---|---|---|---|---|---|---|---|---|---|
| literal | 1.0000→1.0000 (0) | 1.0000→1.0000 | 1.0000→1.0000 | 1.0→1.0 | 0→0 | 0.0661→0.0661 (0) | 2.7432→2.1200 | 7.6240→4.0578 (0.53×) | 118 | 1→1 |
| fts | 0.9492→**0.9661** (+0.0169) | 0.9661→0.9915 (+0.0254) | 0.9661→**1.0000** (+0.0339) | 0.9661→1.0 | 0.0339→0 | 0.1431→**0.9500** (+0.8069) | 5.2475→13.2747 | 10.6836→31.6607 (**2.96×**) | 118 | 1→1 |
| hybrid | 1.0000→1.0000 (0) | 1.0000→1.0000 | 1.0000→1.0000 | 1.0→1.0 | 0→0 | 0.1383→**0.9500** (+0.8117) | 7.0597→15.1445 | 13.5888→36.1086 (**2.66×**) | 236 | 1→1 |

### 2.2 B 组（内容关键词，重点）

| 模式 | R@5 | R@10 | R@20 | cand命中 | 空结果 | 无关比 | P50(ms) | P95(ms) | SQL | rank中位 |
|---|---|---|---|---|---|---|---|---|---|---|
| literal | 0.1610→0.1610 (0) | 0.1610→0.1610 | 0.1610→0.1610 | 0.1610→0.1610 | 0.8390→0.8390 | 0.2895→0.2895 (0) | 1.6397→1.5371 | 3.1907→2.5048 (0.79×) | 118 | 1→1 |
| fts | 0.9153→**0.9237** (+0.0085) | 0.9492→0.9746 (+0.0254) | 0.9661→0.9915 (+0.0254) | 0.9661→0.9915 | 0.0339→0 | 0.2135→**0.9392** (+0.7257) | 4.3200→10.6498 | 9.7268→25.8874 (**2.66×**) | 118 | 1→1 |
| hybrid | 0.9322→0.9322 (0) | 0.9661→0.9831 (+0.0169) | 0.9746→**1.0000** (+0.0254) | 0.9746→1.0 | 0.0254→0 | 0.2295→**0.9388** (+0.7093) | 5.8150→12.2161 | 11.0651→27.2335 (**2.46×**) | 236 | 1→1 |

### 2.3 C 组（题干字段词，重点）

| 模式 | R@5 | R@10 | R@20 | cand命中 | 空结果 | 无关比 | P50(ms) | P95(ms) | SQL | rank中位 |
|---|---|---|---|---|---|---|---|---|---|---|
| literal | 0→0 (0) | 0→0 | 0→0 | 0→0 | 1.0→1.0 | null→null | 1.3647→1.3706 | 2.6603→2.2298 (0.84×) | 118 | null→null |
| fts | 0→**0.3136** (+0.3136) | 0→**0.3983** | 0→**0.5847** | 0→0.5847 | 1.0→**0.0085** (−0.9915) | null→**0.9680** | 4.2165→10.6100 | 9.1701→25.3061 (**2.76×**) | 118 | null→5 |
| hybrid | 0→**0.3136** (+0.3136) | 0→**0.3983** | 0→**0.5847** | 0→0.5847 | 1.0→**0.0085** (−0.9915) | null→**0.9680** | 5.4568→12.0301 | 11.4819→26.9031 (**2.34×**) | 236 | null→5 |

**读表要点**
- `literal` 分支（A/B/C）**逐项完全不变** —— 直接证明 B-2 只动 FTS 分支，未触碰 literal / limit / 预算 / Collector。
- 所有 `fts`/`hybrid` block：候选池 `ranked` 大小中位数从 **1 → 20（满）**，无关比从 0.14–0.23 跳到 **0.94–0.97**，P95 涨到 **2.34–2.96×**。
- B 组 R@5 净增极小（fts +0.0085、hybrid +0）；A 组 R@5 除 fts +0.0169 外不变。召回提升主要集中在原本"整组 0"的 C 组。

---

## 3. 预注册护栏判定（PASS 3 / FAIL 2）

`GUARDRAILS`（实验前写死，未改）：`B_fts_recall_at_5_min=0.9153`、`irrelevant_ratio_max_increase=0.10`、
`p95_latency_max_ratio=2.0`、`A_literal_recall_at_5=1.0`、`A_hybrid_recall_at_5=1.0`。

| 护栏 | 冻结阈值 | 实测 | 判定 |
|---|---|---|---|
| B/fts Recall@5 | ≥ 0.9153 | **0.9237** | ✅ PASS |
| 无关结果比例上升 | ≤ 0.10（绝对） | **+0.8117**（最大，@ A/hybrid） | ❌ **FAIL** |
| P95 延迟 | ≤ 2.0× 原值 | **6/9 block 超限**：A/fts 2.96×、A/hybrid 2.66×、B/fts 2.66×、B/hybrid 2.46×、C/fts 2.76×、C/hybrid 2.34× | ❌ **FAIL** |
| A/literal Recall@5 | = 1.0000 | 1.0000 | ✅ PASS |
| A/hybrid Recall@5 | = 1.0000 | 1.0000 | ✅ PASS |

**判定口径说明**
- 无关比增量按 `group×mode` 取最大；`compare()` 跳过 Control 侧 `irrelevant_result_ratio=null` 的 C 组（无结果可算该比例，不是 0），故最大增量来自 A/hybrid 的 +0.8117。若强行把 C 组 null 视作 0，增量是 0.968，只会更差 —— **不改变 FAIL 结论**。
- P95 护栏逐 block 判定，9 个里 6 个破线；literal 三个 block 均下降（0.53–0.84×），但 fails 由 fts/hybrid 主导。
- 双口径（历史 report / 当前重建）逐条 status **True 一致**，`agent_quality_claim` 两口径均 `False`。

> **按 B-2 任务书"任一护栏破线即关开关回滚"的预注册规则：B-2 简单 OR 化未通过验收。**
> 开关 `fts_or_enabled` 默认 **False**，Treatment 是显式 `--fts-or` 的实验运行，**生产/默认行为完全未变**，因此无需回滚线上代码，只需保持开关关闭。

---

## 4. C 组专项：召回从 0 到 0.31，但不能单独构成成功

- **实际 Recall（必须显式报告）**：`C/fts` 与 `C/hybrid` 均 `R@5=0.3136 / R@10=0.3983 / R@20=0.5847`；`C/literal` 仍全 0。
- **空结果率**：`1.0000 → 0.0085`（118/118 候选全空 → 仅 1 条空），确实"明显下降"。
- **但代价**：无关比 `null → 0.9680`、命中 rank 中位 `null → 5`、`ranked` 池恒为 20 满池、`P95` 2.34–2.76×。
- **失败分层**：`never 118 → 49`（−69 进候选），其中 `hit5 0 → 37`、**`trunc5 0 → 32`**（进候选但落 rank 6–20）、`trunc20` 恒 0。
  即：OR 化把 69 条从"整篇检索不到"救回候选，但只有 37 条进 top-5，32 条被 top-5 截断，且 top-20 里 19/20 是无关 chunk。

> **结论**：C 组召回提升是真实的，但**空结果率下降 / 候选数量增加不能单独构成检索质量提高**（任务书 §四明确要求）。
> 该结论与比较脚本 `agent_quality_claim=False`、`claim_note` 一致；离线基准不调 LLM，不能宣称完整 Agent 质量提升。

---

## 5. B/C 失败分层统计（Control → Treatment）

口径：`never`=目标从未进候选；`trunc5`=进候选、在 ranked 但落 rank 6–20；`trunc20`=进候选但被 top-20 融合挤掉；`hit5`=进 top-5。
`candidate_limit=20` 一次取足，故 `trunc20` 全 0 是**度量设计产物**，不代表排序无问题。

| block | hit5 | trunc5 | trunc20 | never | Δnever | Δhit5 |
|---|---|---|---|---|---|---|
| B/literal | 19→19 | 0→0 | 0→0 | 99→99 | 0 | 0 |
| B/fts | 108→**109** | 6→8 | 0→0 | 4→**1** | −3 | +1 |
| B/hybrid | 110→110 | 5→8 | 0→0 | 3→**0** | −3 | **0** |
| C/literal | 0→0 | 0→0 | 0→0 | 118→118 | 0 | 0 |
| C/fts | 0→**37** | 0→**32** | 0→0 | 118→**49** | −69 | +37 |
| C/hybrid | 0→**37** | 0→**32** | 0→0 | 118→**49** | −69 | +37 |

**要点**：B/hybrid 救回的 3 条 `never` 全部落在 rank 6–20，`hit5` 净增 0 —— 这正是"只放宽布尔关系、不加覆盖度排序"的预期后果：目标进了候选，却排不进 top-5。

---

## 6. 无关比爆炸 / P95 上升的量化归因

| block | 无关比 C→T | ranked 中位 C→T | 候选池(min/中/最大) C→T | P95 C→T |
|---|---|---|---|---|
| A/fts | 0.1431→0.9500 | 1→20 | 0/1/16 → 20/20/20 | 10.68→31.66 (2.96×) |
| A/hybrid | 0.1383→0.9500 | 1→20 | 1/1/16 → 20/20/20 | 13.59→36.11 (2.66×) |
| B/fts | 0.2135→0.9392 | 1→20 | 0/1/20 → 1/20/20 | 9.73→25.89 (2.66×) |
| B/hybrid | 0.2295→0.9388 | 1→20 | 0/1/33 → 1/20/35 | 11.07→27.23 (2.46×) |
| C/fts | null→0.9680 | 0→20 | 0/0/0 → 0/20/20 | 9.17→25.31 (2.76×) |
| C/hybrid | null→0.9680 | 0→20 | 0/0/0 → 0/20/20 | 11.48→26.90 (2.34×) |

**根因（结构性，非偶发）**：`to_tsquery('simple','t1|t2|…|t8')` 把 AND 交集变成 OR 并集。
C 组 8 词查询里含大量通用学术/题干词（method / describe / what / does / model …），`simple` 配置下
几乎每个 chunk 都至少命中一个词 → 匹配面从"精确少量"扩到"近乎全表" →
① `ts_rank` 需对大量行计分（P95 上升，SQL 语句数不变 = 1416→1416）；
② top-20 里 19/20 是"仅匹配 1 个高频通用词"的无关 chunk（无关比 ≈ 0.95）；
③ 目标 chunk 即使含全部词，因单词词频不占优，未必进 top-5（见 §5 `trunc5` 增加）。

> 这**证实**了 B-2 任务书"第一轮只改变 AND/OR 布尔关系，不同时引入覆盖度排序/加权"的已知风险：
> 只改布尔关系，precision 崩塌。GIN 表达式索引 `ix_chunks_content_fts` 仍可用（`@@` 左侧 `to_tsvector` 未变），
> 但"索引可用" ≠ "结果可用" —— 匹配面扩大本身就让索引选择性与 `ts_rank` 计算量恶化。

---

## 7. 深页证据排序分析（p2+，n=15 锚点）

| 模式 | R@5 C→T | R@20 C→T |
|---|---|---|
| A/literal · A/fts · A/hybrid | 1.0000→1.0000 | 1.0000→1.0000 |
| B/literal | 0.0667→0.0667 | 0.0667→0.0667 |
| B/fts · B/hybrid | 0.8667→0.8667 | 1.0000→1.0000 |
| C/literal | 0→0 | 0→0 |
| C/fts · C/hybrid | 0→**0.0667** (1/15) | 0→**0.2667** (4/15) |

**结论**：A/B 组深页指标**逐项不变**（literal 未动；B/fts 深页 R@20 本就 1.0）。C 组深页虽有 0→0.2667 的
@20 提升，但 @5 仅 1/15。**再次证明"深页普遍排名靠后"不是 SQL 层瓶颈**（与 B-0 只读分析一致）；
OR 化并未针对深页产生结构性收益，只是把"整篇检索不到"变成"能返回但大多无关"。

---

## 8. 语料指纹与"严格同语料对照"边界

- Control `manifest`：**无 `corpus_fingerprint`**（2026-11-24 冻结运行早于指纹采集，且已被 `--from-rows` 覆盖）。
- Treatment `manifest.experiment.corpus_fingerprint`：`parsed_documents=108`、`total_chunks=18219`、
  `content_md5=b2a411df4322553218b767db7ecc26eb`。
- **`corpus_verdict = unverified`**：Control 侧无指纹，历史产物**无法机器证明同语料**，
  按预注册规则**不得称为严格同语料对照**（比较脚本明确判 `unverified`，不假装 `match`）。

**关于 `parsed_documents=108` 的口径澄清（避免过度解读）**
- 采集 SQL：`parsed_documents = COUNT(documents WHERE parse_status='parsed')`；
  `total_chunks = COUNT(chunks)`；`content_md5 = md5(sum(id) : sum(length(content)) : count(*))`。
- 长期记忆中 M6-B 的"106 个 document 行"是**文档行总数**（含重复行/占位/未 parsed），与
  `parse_status='parsed'` 过滤计数**口径不同**；Control 侧无对照值，**不得据此推断"语料变化量"**。
- `total_chunks=18219` 与 M6-B 冻结记录（18,219）一致，是一个**弱的、间接的一致性信号**，
  但 Control 侧没有 `content_md5` 可逐字节核对，因此不足以升级为 `match`。
- 若要做真正的严格同语料对照，需在**双方 manifest 都记录同一 fingerprint** 的条件下重跑
  （本轮 Control 是历史冻结产物，不回改、不重跑）。

---

## 9. 结论与决策（停止，等待确认）

### 9.1 机器判定
- 护栏 **PASS 3 / FAIL 2**（无关比 +0.8117 ≫ 0.10；P95 6/9 block 2.34–2.96× ≫ 2.0×）。
- `agent_quality_claim = False`；`corpus_verdict = unverified`。
- C/fts 与 C/hybrid 实际 `R@5/10/20 = 0.3136 / 0.3983 / 0.5847`（空结果率 1.0→0.0085）。

### 9.2 判定
**B-2 简单 OR 化未通过实验前冻结的护栏，按预注册规则应停止，保持 `fts_or_enabled=False`。**
理由：C 组召回从 0 到 0.31 是真实收益，但换来 0.94–0.97 的无关比与 2.3–3.0× 的 P95，
且 B 组（更接近真实查询）R@5 净增 ≤ 0.0085、hybrid 净增 0。这是"候选变多、precision 崩塌"，
**不是检索质量提高**。默认开关本就关闭，生产行为未变，无需回滚代码。

任务书明确"如发现简单 OR 化存在不可接受的安全或语义风险，应停止并报告，**不要自行扩展成复杂检索重构**"。
本轮观测到的是质量/性能护栏未过，同属"应停止并报告"情形 —— **本轮不提出也不实施新算法**。

### 9.3 若用户决定继续（需单独批准，本轮不做）
任何第二轮都属于"复杂检索重构"，需新的任务书与新一轮测试先行，方向仅作记录、不构成推荐：
覆盖度排序（要求命中词项数 ≥ 阈值）、词项加权/停用词、phrase + OR 混合、最小命中阈值短路、
或对 C 组查询构造本身（题干元词）做改造。**每一种都必须重新冻结护栏并重跑 Control/Treatment。**

### 9.4 WSL 复现命令（产出正式对照 JSON，纯读文件、不连库、不调模型）
```bash
.venv/bin/python -m scripts.b0_compare_control_treatment \
    --control-rows   evaluation/results/agent_quality_b0_20261124-wsl1.rows.json \
    --treatment-rows evaluation/results/agent_quality_b0_b2-treatment-wsl1.rows.json \
    --control-manifest   evaluation/results/agent_quality_b0_20261124-wsl1.manifest.json \
    --treatment-manifest evaluation/results/agent_quality_b0_b2-treatment-wsl1.manifest.json \
    --out evaluation/results/agent_quality_b2_comparison.json
```
本文 §3 的判定已用同一 `compare()`（双口径）交叉验证，结论一致；上述命令可在 WSL 侧落地正式产物。

---

## 10. 诚实边界清单

1. **不得宣称召回率/检索质量提升**：护栏 2 FAIL，`agent_quality_claim=False`；候选增多、空结果率下降
   单独不构成成功（任务书 §四）。
2. **A 组是锚点原文上界**，不是真实用户查询能力；R@5 的 +0.0169 不可当作用户侧收益。
3. **两种 Recall 分母不同**：本基准的 *PostgreSQL Retrieval Recall* 与 M6-B `0.542`
   (*Agent Collected Evidence Recall*，受 `max_evidence=10` 与工具预算约束) **禁止混用**。
4. **`corpus_verdict=unverified`**，不得称严格同语料对照；`total_chunks=18219` 仅为弱信号。
5. **`parsed_documents=108` 与"106 文档行"口径不同**，无 Control 对照，不得推断语料变化量。
6. **DB 测试与离线结果分别报告**：隔离测试（B-2 第一批）全实跑；本轮 DB 测试 18 passed 由用户回传；
   Treatment 1062 行由用户在 WSL 执行。本轮分析不连库、不调模型。
7. **延迟跨次运行不可比**：Control 与 Treatment 是不同时间、不同机器负载/PG 缓存状态下的两次实跑，
   P95 含环境噪声；但护栏是**实验前冻结**的，按数字判定仍为 FAIL，方法学局限不能用于洗掉 FAIL。
8. **默认开关关闭**，本次 FAIL 不等于线上退化；历史 Control manifest 的只读审计丢失事实未回改。
9. 本轮**唯一新增文件**为本文；全部产物未提交、未推送（`HEAD` 仍 `20ce209`）。

---

**本轮到此停止，等待用户确认后再决定下一步。**
