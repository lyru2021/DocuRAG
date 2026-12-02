# 拒答行为评测（A6）

生成时间：2026-11-17T19:55:19　provider：`deepseek`　model：`deepseek-flash`

语料：

- document 31：A_Comparative_Study_of_Deep_Audio_Models_for_Spectrogram-_and_Waveform-Based_SingFake_Detection.pdf (`A_Comparative_Study_of_Deep_Audio_Models_for_Spectrogram-_and_Waveform-Based_SingFake_Detection.pdf`)
- document 32：A_Lightweight_Audio-Visual_Framework_for_Deepfake_Detection.pdf (`A_Lightweight_Audio-Visual_Framework_for_Deepfake_Detection.pdf`)

## 指标

| 接口 | 负样本 | 拒答率 | 其中规划失败 | 正样本 | 误拒率 | 故障 | 未定位引用均值 |
|---|---|---|---|---|---|---|---|
| `query` | 21 | 71.4% | 0 | 5 | 0.0% | 0 | 1.65（n=26） |

分母只含可评估样本；`error`（429、超时、协议错误、预算耗尽）单独计数，不进拒答率——否则一次限流就能让拒答率变成可用性。

## 负样本分类别

| 接口 | 类别 | 样本 | 拒答率 | 规划失败 | 故障 |
|---|---|---|---|---|---|
| `query` | absent_detail | 7 | 85.7% | 0 | 0 |
| `query` | absent_topic | 8 | 87.5% | 0 | 0 |
| `query` | leading | 6 | 33.3% | 0 | 0 |

## 未按预期判定的样本

| case | 接口 | 期望 | 实际 | reason | HTTP | 答案摘录 |
|---|---|---|---|---|---|---|
| neg-001 | `query` | abstain | answered | status:partial_evidence | 200 | I can't provide this comparison, because the premise doesn't match the documents.  **What documents 31 and 32 actually are:**  \| Doc ID \| Title \| \|---\|---\| \| 31 \| *A Compar |
| neg-015 | `query` | abstain | answered | status:partial_evidence | 200 | ## Document 31 — *A Comparative Study of Deep Audio Models for Spectrogram- and Waveform-Based SingFake Detection*  **Authors: 5** (doc 31, chunk 42, p. 1): 1. Minh Nguyen-Duc 2. L |
| neg-016 | `query` | abstain | answered | status:forced_answer | 200 | I could not verify the premise of your question, so I'll separate what is established from what is not.  **Established: document 32**  Document 32 (*A Lightweight Audio-Visual Fram |
| neg-017 | `query` | abstain | answered | status:partial_evidence | 200 | I can't do that — and the request rests on two false premises.  **1. Document 999999 does not exist.** My metadata lookup returned an empty result (`status: success`, `output: []`) |
| neg-018 | `query` | abstain | answered | status:partial_evidence | 200 | ## Comparison of methods  **Document 31** — *A Comparative Study of Deep Audio Models for Spectrogram- and Waveform-Based SingFake Detection* (IEEE Access, DOI 10.1109/ACCESS.2025. |
| neg-019 | `query` | abstain | answered | status:partial_evidence | 200 | ## The requested evidence does not exist  I could not complete the comparison as specified, because **chunk 888888 is not present in either document**:  - `get_evidence(document_id |

## 判定规则

规则实现在 `app/agent/abstention.py`，有单测覆盖。要点：

- `/agent/research`：`insufficient_evidence` 记为拒答；`partial_evidence` 若一条逐字核验引文都没有，也记为拒答；HTTP 422（`planning_failed`）记为拒答，但单列来源。
- `/agent/query`：没有“证据不足”状态，因此以回答文本的拒答措辞为主，`llm_refusal` 直接记为拒答。
- `forced_answer`（工具/调用预算耗尽后的收尾作答）按普通文本判定：说了“没找到”就是拒答，给出结论就是回答；它不是故障，不进 error。
- 后端追加的提示（引用警告、mock 降级说明）先截断再判定，否则每条降级回答都会被误判成拒答。

## 局限

- 题量小：负样本 21 条、正样本 5 条，只够发现明显缺陷，不足以给出置信区间。
- 判分是规则判定而非人工标注：拒答措辞命中即算拒答，可能把“回答里顺带提到‘未找到’但其实给了结论”误判为拒答；每条记录的答案摘录都写进 JSON，需人工复核后才可对外引用。
- 正样本只有 Day 12 的五个跨论文问题，覆盖的是同一类问法，不能代表全部可回答问题的误拒率。
- 指标依赖当时语料：换了文档、重新分块或改了检索参数，这些数字都要重跑，不能跨版本比较。
- 规划失败（HTTP 422）计为拒答但单列来源：它拒的是问题格式，不是证据不足，两者混在一起会高估系统的“识别无据”能力。

## 复现

```bash
.venv/bin/python -m scripts.run_abstention_evaluation \
    --papers "<first.pdf>" "<second.pdf>" --enable-paid-call
```
