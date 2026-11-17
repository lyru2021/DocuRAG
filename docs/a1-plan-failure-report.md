# A1：规划失败不得以异常或"证据不足"呈现

## 问题

`choose_retrieval_query()`（`app/agent/research_planner.py`）在问题不含任何已知检索意图词时
抛出裸 `ValueError`，而 `plan_node`（`app/agent/research_graph.py`）只捕获
`ResearchPlanningError`。`ResearchPlanningError` 是 `ValueError` 的子类，子类能被子类捕获，
父类不能被子类捕获——所以这个异常会穿透整个 `graph.invoke()`。

触发条件很宽：问题里写了两个文档 ID，但研究维度用了白名单外的说法，例如
"Compare document 31 and document 32 on their ablation studies"。

第二个问题更隐蔽：即使规划正常失败（例如只给了一个文档 ID），`answer_node` 也会把
`status` 覆盖成 `insufficient_evidence`。调用方看到的是"检索过了，但库里没有证据"，
而真实原因是"问题需要改写，根本没有检索"。这两种情况的处置完全不同——前者该重试或换语料，
后者该让用户补全问题。

## 改动

| 文件 | 改动 |
|---|---|
| `app/agent/research_planner.py` | `choose_retrieval_query()` 末尾改为抛 `ResearchPlanningError`，消息不变 |
| `app/agent/research_graph.py` | `answer_node()` 开头识别 `status == "planning_failed"`，提前返回可读说明并保留该状态 |
| `tests/test_research_planner.py` | 新增 `test_planner_raises_planning_error_for_unknown_intent` |
| `tests/test_research_plan_failure.py` | 新增，4 个用例，覆盖图级行为 |

`plan_node` 的 `except` 子句**没有**放宽到 `except Exception`——那会把真正的编程错误
（比如 `KeyError`）也吞成"规划失败"，掩盖 bug。异常类型对上了就够了。

规划失败时新增的回答：

```
无法为该问题生成可靠的检索计划，因此没有执行任何检索。请在问题中明确写出
至少两篇论文的 ID（例如 document 31 和 document 32），并说明要比较的研究维度
（方法、数据集、评价指标或结论）。
规划失败原因：<原始异常消息>
```

## 为什么保留 `planning_failed` 状态，而不是维持 `insufficient_evidence`

因为 A4 要把这个 Graph 挂到 `POST /agent/research` 上，需要把规划失败映射成 422、
把证据不足映射成 200。如果状态被覆盖，路由只能去翻 `steps` 列表猜原因，既脆弱又容易写错。
状态是给机器看的契约，`steps` 是给人看的审计记录，两者不该互相顶替。

## 因语义变化而修改的既有断言（3 处）

按项目约定，每处都在测试 docstring 里写明了旧行为为何不再正确。

1. `tests/test_research_graph.py::test_graph_reports_insufficient_evidence`
   原问题 `"Compare two papers"` 不含文档 ID，实际命中的是规划失败分支，
   测的根本不是"证据不足"。改用 `"Compare document 31 and document 32 for deepfake detection"`
   后，才真正走到"有合法计划、但没检索到证据"的路径。**这是修正用例的测量目标，不是放宽断言。**
2. `tests/test_research_graph.py::test_graph_skips_retrieval_when_planning_fails`
   `status` 断言由 `insufficient_evidence` 改为 `planning_failed`；步骤断言
   `["plan", "answer"]` 与 `steps[0].status == "failed"` 保持不变。
3. `tests/test_research_retrieval.py::test_graph_runs_retrieval_only_for_valid_plan`
   `status` 同上改为 `planning_failed`；`tool_calls == 0`、`calls == []` 保持不变。

未改动的相关用例：`tests/test_research_field_graph.py::test_planning_failure_skips_field_classification`
只断言 `field_candidates == {}`、`tool_calls == 0` 和步骤序列，对状态无依赖，故无需修改。

## 验证

```bash
python -m scripts.run_tests -q --tb=short tests/test_research_planner.py tests/test_research_plan_failure.py
python -m scripts.run_tests -q --tb=short tests -k "research or evidence_matrix or evidence_judge"
python -m scripts.run_tests -q --tb=short
```

预期：新增 5 个用例通过；三处修正后的断言通过；全量通过数不低于基线。

**已在离线环境验证的部分**（本机 Windows Python 仅标准库，无 langgraph/pydantic，
无法运行 pytest，故直接验证了不依赖第三方库的规划器层）：

```
OK   unknown intent -> ResearchPlanningError: Cannot determine a reliable retrieval query
OK   valid question -> 2 tasks, ids=[31, 32], mode=['literal','literal'], query=['model','model']
OK   single document -> ResearchPlanningError: At least two explicit document IDs are required
```

即异常类型与正常规划路径均已确认。图级行为（`answer_node` 提前返回）**尚未实际运行**，
需你在 WSL 内执行上面的命令确认。

## 未覆盖

- 规划器仍是关键词白名单，不认识 "ablation studies"、"baseline"、"hyperparameters" 等常见研究维度。
  本修复只保证"看不懂时优雅失败"，不保证"能看懂更多问题"——后者留给 A3 的重构。
- 中文问题只覆盖 `数据集`/`实验条件`/`评价指标`/`研究结论`/`研究方法`/`深度伪造` 等有限词表。
- `answer_node` 的提前返回没有重新计算 `evidence_matrix` / `evidence_judgement`，
  因为此路径下两者本来就是空的。若将来允许"部分规划成功"，这里需要重新审视。
