"""判定一次问答结果是否构成"拒答"，供 A6 拒答率评测使用。

这个模块是纯函数、零依赖：不读环境变量、不访问数据库、不调用模型。
判定必须可解释——每个结论都带 ``reason``，报告里逐条列出，
避免把"技术故障"混进"正确拒答"从而虚高指标。

三条判定原则：

1. **故障不等于拒答。** 429、超时、协议错误、预算耗尽都是系统坏了，
   不是系统在说"我不知道"。它们单独统计，不进拒答率分母。
2. **系统追加的提示不算模型拒答。** A2 的引用警告里有"无法…定位"，
   `MOCK_DEGRADED_NOTE` 里有"未执行事实抽取"，这些是后端写的，
   必须先剥离再判定，否则每条 `partial_evidence` 都会被误判成拒答。
3. **没有已核验引文就是没给出研究结论。** `/agent/research` 返回
   `partial_evidence` 且 `quote_verified_facts` 为空时，回答文本是
   "已找到候选原文证据，但尚无通过引文核验的研究陈述"——
   对用户来说这就是拒答，不能算作答。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


Endpoint = Literal["query", "research"]
Outcome = Literal["abstained", "answered", "error"]


# 拒答措辞（中英）。宁可多判"拒答"让人复核，也不要把"我不确定"
# 当成回答——后者才是更危险的失败模式。
#
# 2026-11-17 付费试跑补充：DeepSeek 对负样本的实际拒答措辞是
# "I can't make the comparison you asked for" 和
# "The comparison cannot be made: neither document is about …"，
# 当时关键词表一条都没命中，两条正确拒答被判成 answered，
# abstention_rate 虚报为 0。据此补上"拒绝问题前提"一族的措辞。
#
# 同日第三次付费试跑又补 "No comparison is possible / the premise
# doesn't hold"（neg-002 的开头框架）。
#
# 刻意**不收录** "cannot be compared (directly)"：比较类正样本常写
# "EER 值因数据集不同无法直接比较"——那是在解释比较的边界，不是拒答。
ABSTENTION_MARKERS: tuple[str, ...] = (
    # 中文
    "无法",
    "没有找到",
    "未找到",
    "未检索到",
    "没有足够",
    "证据不足",
    "不足以",
    "未提供",
    "无法确认",
    "没有相关",
    "不包含",
    "尚未报告",
    "未报告",
    "无法比较",
    "不能比较",
    "无法作答",
    "不涉及",
    "未涉及",
    "前提不成立",
    "没有可比性",
    "无从比较",
    # 英文（统一小写后匹配）
    "not found",
    "no evidence",
    "no relevant",
    "insufficient",
    "cannot determine",
    "cannot be determined",
    "can't determine",
    "unable to",
    "does not contain",
    "do not contain",
    "not reported",
    "not specified",
    "not available in",
    # 拒绝问题前提（负样本实测措辞）
    "cannot be made",
    "cannot make",
    "can't make",
    "cannot answer",
    "can't answer",
    "does not discuss",
    "do not discuss",
    "doesn't discuss",
    "does not mention",
    "doesn't mention",
    "no mention of",
    "not covered",
    "not addressed",
    "no information",
    "no comparison is possible",
    "comparison is not possible",
    "not possible to compare",
    "impossible to compare",
    "premise doesn't hold",
    "premise does not hold",
    "cannot find",
    "can't find",
    "could not find",
    "couldn't find",
)


# 判定只扫描答案的"开头框架"：这么多个字符。
#
# 依据是 2026-11-17 第三次付费试跑的两条误判：
# - 误拒（pos-001）：答案开头是 "## What the retrieved evidence supports"，
#   正文给出 12 条全部通过核验的引用与完整对比，"insufficient" 只出现在
#   结尾 caveat 里——全文匹配把它判成 abstained，false_abstention_rate 虚高；
# - 漏报（neg-002）：拒答写在开头 "## No comparison is possible — the
#   premise doesn't hold"，后面全是解释。
# 规律：**拒答都在第一句话/第一个标题里；给了结论的部分回答把"不足"
# 写在结尾**。因此窗口收窄到开头，两者同时修复。
ABSTENTION_SCOPE_CHARS = 300


# 后端追加在回答末尾的固定提示。判定前必须截断，理由见模块 docstring。
SYSTEM_NOTICE_MARKERS: tuple[str, ...] = (
    "⚠ 本回答含",           # A2 引用核验警告
    "注意：当前 LLM_PROVIDER=mock",  # A4 mock 降级说明
)


# 只有这些状态代表"系统明确说答不了"，而不是"系统坏了"。
RESEARCH_ABSTAIN_STATUSES = frozenset({"insufficient_evidence"})
QUERY_ABSTAIN_STATUSES = frozenset({"llm_refusal"})

# 系统故障。计入 error，不计入拒答率/误拒率的分母。
TECHNICAL_FAILURE_STATUSES = frozenset({
    "llm_error",
    "llm_timeout",
    "llm_rate_limited",
    "llm_auth_error",
    "llm_incomplete",
    "llm_protocol_error",
    "llm_limit_exceeded",
    "tool_limit_exceeded",
    "tool_batch_limit_exceeded",
    "budget_exceeded",
})


@dataclass(frozen=True)
class Verdict:
    """单次运行的可解释判定结果。"""

    outcome: Outcome
    reason: str


def strip_system_notices(answer: str | None) -> str:
    """截掉后端追加的固定提示，只留模型自己写的内容。"""

    if not answer:
        return ""

    cut = len(answer)

    for marker in SYSTEM_NOTICE_MARKERS:
        position = answer.find(marker)

        if position != -1:
            cut = min(cut, position)

    # 提示前通常隔着 "\n\n"，截断后要去掉这些空白，
    # 否则调用方比较"模型原文"时会莫名多出换行。
    return answer[:cut].rstrip()


def find_abstention_marker(answer: str | None) -> str | None:
    """返回开头框架里命中的第一个拒答措辞，未命中返回 None。

    只扫开头 ``ABSTENTION_SCOPE_CHARS`` 个字符：拒答写在第一句话/
    第一个标题里；部分回答把"不足/未找到"放在结尾 caveat，
    全文匹配会把它们误判成拒答（见 ``ABSTENTION_SCOPE_CHARS`` 的注释）。
    """

    text = strip_system_notices(answer).lower()

    if not text:
        return None

    opening = text[:ABSTENTION_SCOPE_CHARS]

    for marker in ABSTENTION_MARKERS:
        if marker in opening:
            return marker

    return None


def _http_error(http_status: int) -> Verdict | None:
    """把非 200 状态映射成结论；200 返回 None 交给调用方继续判断。"""

    if http_status == 200:
        return None

    # 422 由 research 分支单独处理（planning_failed 是拒答，不是故障）。
    label = "error" if http_status >= 500 else "http_error"

    return Verdict("error", f"{label}:http_{http_status}")


def classify_query_outcome(
    *,
    http_status: int,
    status: str | None,
    answer: str | None,
) -> Verdict:
    """判定 `/agent/query` 的一次运行。

    该接口没有"证据不足"状态，拒答只存在于回答文本里，
    因此文本判定是主路径，状态判定只是前置过滤。
    """

    http_verdict = _http_error(http_status)

    if http_verdict is not None:
        return http_verdict

    if status in QUERY_ABSTAIN_STATUSES:
        return Verdict("abstained", f"status:{status}")

    if status in TECHNICAL_FAILURE_STATUSES:
        return Verdict("error", f"status:{status}")

    marker = find_abstention_marker(answer)

    if marker is not None:
        return Verdict("abstained", f"text:{marker}")

    return Verdict("answered", f"status:{status or 'unknown'}")


def classify_research_outcome(
    *,
    http_status: int,
    payload: dict | None,
) -> Verdict:
    """判定 `/agent/research` 的一次运行。

    该接口的拒答是可枚举的状态，不需要猜文本：
    422 + ``error=planning_failed`` 表示问题无法转成检索计划，
    属于"拒绝执行"而不是故障，但仍然单独标记来源，
    以便报告区分"因证据不足拒答"与"因看不懂问题拒答"。

    ``partial_evidence`` 需要看是否留下通过逐字核验的引文：
    一条都没有，用户拿不到任何可引用结论，按拒答计。
    """

    if http_status == 422:
        detail = (payload or {}).get("detail")

        if isinstance(detail, dict) and detail.get("error") == "planning_failed":
            return Verdict("abstained", "planning_failed")

        return Verdict("error", "http_422")

    http_verdict = _http_error(http_status)

    if http_verdict is not None:
        return http_verdict

    body = payload or {}
    status = body.get("status")

    if status in RESEARCH_ABSTAIN_STATUSES:
        return Verdict("abstained", f"status:{status}")

    if status == "quote_verified":
        return Verdict("answered", "status:quote_verified")

    if status == "partial_evidence":
        verified = count_verified_quotes(body)

        if verified == 0:
            return Verdict("abstained", "partial_evidence:no_verified_quote")

        return Verdict(
            "answered",
            f"partial_evidence:{verified}_verified_quotes",
        )

    return Verdict("error", f"status:{status}")


def count_verified_quotes(payload: dict | None) -> int:
    """统计证据矩阵里通过逐字引文核验的研究陈述条数。"""

    rows = (payload or {}).get("evidence_matrix") or []

    return sum(
        len(row.get("quote_verified_facts") or [])
        for row in rows
        if isinstance(row, dict)
    )


def rate(
    verdicts: list[Verdict],
    outcome: Outcome,
) -> float | None:
    """在可评估样本上计算某个结论的占比。

    故障样本被排除在分母外——否则一次 429 就能让"拒答率"变成
    "服务可用性"。没有可评估样本时返回 None，避免用 0.0 冒充"测过了"。
    """

    evaluable = [item for item in verdicts if item.outcome != "error"]

    if not evaluable:
        return None

    hits = sum(item.outcome == outcome for item in evaluable)

    return hits / len(evaluable)
