"""P0-4 Agent 质量评估：题集、锚点解析与四层指标。

拆成四个模块，职责互不重叠：

- ``schema``：题集模型。校验「题面合法」——类别、预期行为、目标文档、
  证据锚点是否自洽。不碰数据库，不读文件。
- ``dataset``：把 JSON 读成模型，算 ``dataset_sha256``，做类别计数校验，
  替换题面里的 ``{first}`` / ``{second}`` 占位符。纯函数，可离线单测。
- ``anchors``：把「文本锚点 + 页码」解析成具体 chunk。**唯一**碰数据库的模块，
  解析失败或命中多个 chunk 一律报错，绝不退回模糊匹配。
- ``metrics``：检索 / 引用 / 回答（自动部分）/ 工程 四层指标，输入
  ``CaseRun``，输出纯 dict。不做 IO，不调模型，可在 ``--recompute-from``
  时对历史结果重算。
- ``diagnostics``：确定性失败分层（M3）。先独立检查每个适用层，再按
  ``engineering > retrieval > citation > semantic > none`` 选唯一主层级；
  ``not_evaluated`` 是独立状态，未审核的语义字段不冒充通过或失败。
  输出只含计数与记录引用，可追溯到 ``CaseRun``。
- ``human_review``：人工语义审核（M4）。CSV 模板导出（一律 unreviewed 空行，
  绝不预填自动结果）、填写导入（表头 / 枚举 / 重复 case_id /
  ``evaluation_run_id``+``dataset_sha256`` 双绑定全量校验）、
  ``merge_reviews`` 防覆盖合并、``review_progress``（分母=全部待审样本）与
  ``semantic_quality``（分母=已审且可判定样本）分表统计。
  语义判断四值 supported / unsupported / uncertain / not_applicable，
  经 ``to_diagnostic_review`` 投影成 M3 的 ``HumanReview``。
- ``harness``（M5）：统一评估入口。``run_dry_run`` 预检（结构上不可能
  调 Provider）、``run_real_evaluation``（付费闸门 + ``BudgetGuard``
  题数/token/调用/费用四维预算 + 逐题原子落盘，单题失败不连坐）、
  快照 IO 与校验、``recompute_from_snapshot``（只读快照重算）。
- ``report``（M5）：快照→CaseRun 重建、派生报告构建与 Markdown 渲染。
  ``generated_at`` 是唯一非确定性字段；报告文件永不覆盖快照。

设计取向：宁可导入失败，也不要"看起来跑通了但证据其实是错的"；
宁可报告 ``n/a``，也不要拿 0.0 冒充"测过了"；
宁可标 ``not_evaluated``，也不要把没检查的阶段算成"没问题"。
"""
