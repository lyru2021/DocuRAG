"""核验回答正文中的引用能否在检索证据中定位。

只做字符串解析与集合比对：不调用模型，也不访问数据库，
因此可以脱离 FastAPI 和数据库单独测试。

设计意图：`status="completed"` 过去只代表"模型跑完了"，不代表"回答可信"。
本模块把回答里声明的 document / chunk / page 与工具实际返回的证据逐一比对，
让"不可定位的引用"变成一个可被调用方看到的事实，而不是只写在提示词里的约束。
"""

import re
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

from app.agent.evidence import AgentEvidence
from app.agent.research_planner import DOCUMENT_PATTERN


# 与 DOCUMENT_PATTERN 保持同一套前缀语义，避免两处漂移。
CHUNK_PATTERN = re.compile(
    r"(?:chunk(?:\s*_?\s*id)?|分块(?:\s*id)?|文本块(?:\s*id)?)"
    r"\s*(?:=|:|：|#)?\s*(\d+)",
    flags=re.IGNORECASE,
)

# 页码支持 "page 3" / "pages 3-4" / "p. 3" / "pp. 3-4" / "第 3 页" / "第3-4页"。
# `(?![0-9])` 防止回溯把 "第31章" 截成 "第3"；尾部否定断言排除 "第31章/第3节/第2表"。
PAGE_PATTERN = re.compile(
    r"(?:\b(?:pages?|pp?\.)|第)\s*(\d+)(?![0-9])"
    r"(?:\s*[-–—~至到]\s*(\d+)(?![0-9]))?"
    r"\s*页?(?![章节表图])",
    flags=re.IGNORECASE,
)

# 同一处引用内部的分隔符（逗号、顿号、and 等）远短于该窗口；
# 超过窗口或跨越句末标点则认为属于不同的引用，避免把两句话的页码拼到一起。
_ATTACH_WINDOW = 60
_SENTENCE_BREAK = re.compile(r"[.!?。！？;；\n]")


class CitationClaim(BaseModel):
    """回答正文中的一处引用声明，字段为 None 表示未声明。"""

    model_config = ConfigDict(extra="forbid")

    document_id: int | None = None
    chunk_id: int | None = None
    page_start: int | None = None
    page_end: int | None = None
    span: tuple[int, int] = Field(
        description="该引用在回答正文中的字符区间，便于前端高亮。"
    )


class CitationAudit(BaseModel):
    """汇总一次回答的引用核验结果。"""

    model_config = ConfigDict(extra="forbid")

    total_claims: int
    supported: int
    unsupported: list[CitationClaim] = Field(default_factory=list)
    page_mismatched: list[CitationClaim] = Field(default_factory=list)
    has_any_citation: bool


@dataclass(frozen=True)
class _Token:
    """回答正文中识别出的一处引用片段。"""

    start: int
    end: int
    kind: str
    number: int
    second: int | None = None


@dataclass
class _Draft:
    """正在拼装的引用声明。"""

    start: int
    document_id: int | None = None
    chunk_id: int | None = None
    page_start: int | None = None
    page_end: int | None = None
    end: int = 0


def _find_tokens(answer: str) -> list[_Token]:
    """按出现顺序收集所有引用片段。"""

    tokens: list[_Token] = []

    for match in DOCUMENT_PATTERN.finditer(answer):
        value = int(match.group(1))

        if value > 0:
            tokens.append(
                _Token(match.start(), match.end(), "document", value)
            )

    for match in CHUNK_PATTERN.finditer(answer):
        value = int(match.group(1))

        if value > 0:
            tokens.append(
                _Token(match.start(), match.end(), "chunk", value)
            )

    for match in PAGE_PATTERN.finditer(answer):
        first = int(match.group(1))
        second = int(match.group(2)) if match.group(2) else first

        if first <= 0 or second <= 0:
            continue

        tokens.append(
            _Token(
                match.start(),
                match.end(),
                "page",
                min(first, second),
                max(first, second),
            )
        )

    tokens.sort(key=lambda token: (token.start, token.end))
    return tokens


def _group_tokens(tokens: list[_Token], answer: str) -> list[list[_Token]]:
    """把相邻且未被句末标点隔开的片段归为同一处引用。"""

    groups: list[list[_Token]] = []
    current: list[_Token] = []

    for token in tokens:
        if current:
            previous = current[-1]
            gap = token.start - previous.end
            separated = _SENTENCE_BREAK.search(
                answer,
                previous.end,
                token.start,
            )

            if gap > _ATTACH_WINDOW or separated:
                groups.append(current)
                current = []

        current.append(token)

    if current:
        groups.append(current)

    return groups


def _close(draft: _Draft) -> CitationClaim:
    """把草稿固化为一条引用声明。"""

    return CitationClaim(
        document_id=draft.document_id,
        chunk_id=draft.chunk_id,
        page_start=draft.page_start,
        page_end=draft.page_end,
        span=(draft.start, draft.end),
    )


def _claims_in_group(group: list[_Token]) -> list[CitationClaim]:
    """同组内重复出现的维度另起一条声明，避免被静默覆盖。"""

    claims: list[CitationClaim] = []
    draft = _Draft(start=group[0].start)

    for token in group:
        if token.kind == "document":
            if (
                draft.document_id is not None
                or draft.chunk_id is not None
                or draft.page_start is not None
            ):
                claims.append(_close(draft))
                draft = _Draft(start=token.start)

            draft.document_id = token.number
        elif token.kind == "chunk":
            if (
                draft.chunk_id is not None
                or draft.page_start is not None
            ):
                claims.append(_close(draft))
                draft = _Draft(
                    start=token.start,
                    document_id=draft.document_id,
                )

            draft.chunk_id = token.number
        else:
            if draft.page_start is not None:
                claims.append(_close(draft))
                draft = _Draft(
                    start=token.start,
                    document_id=draft.document_id,
                    chunk_id=draft.chunk_id,
                )

            draft.page_start = token.number
            draft.page_end = token.second or token.number

        draft.end = token.end

    claims.append(_close(draft))
    return claims


def extract_citation_claims(answer: str) -> list[CitationClaim]:
    """提取回答正文中的引用声明，按出现顺序去重。"""

    if not answer:
        return []

    claims: list[CitationClaim] = []

    for group in _group_tokens(_find_tokens(answer), answer):
        claims.extend(_claims_in_group(group))

    # 同一处引用重复写多次不应被算作多条，否则计数会失真。
    unique: list[CitationClaim] = []
    seen: set[tuple[int | None, ...]] = set()

    for claim in claims:
        key = (
            claim.document_id,
            claim.chunk_id,
            claim.page_start,
            claim.page_end,
        )

        if key in seen:
            continue

        seen.add(key)
        unique.append(claim)

    return unique


def _match_candidates(
    claim: CitationClaim,
    evidence: list[AgentEvidence],
) -> list[AgentEvidence]:
    """按声明里出现的维度筛出候选证据。"""

    if claim.document_id is None and claim.chunk_id is None:
        return list(evidence)

    candidates: list[AgentEvidence] = []

    for item in evidence:
        if (
            claim.document_id is not None
            and item.document_id != claim.document_id
        ):
            continue

        if (
            claim.chunk_id is not None
            and item.chunk_id != claim.chunk_id
        ):
            continue

        candidates.append(item)

    return candidates


def _page_gap(
    page_start: int,
    page_end: int,
    evidence_page_start: int,
    evidence_page_end: int,
) -> int:
    """返回声明页码与证据页码区间的距离，重叠时为 0。"""

    if page_end < evidence_page_start:
        return evidence_page_start - page_end

    if page_start > evidence_page_end:
        return page_start - evidence_page_end

    return 0


def audit_answer_citations(
    answer: str,
    evidence: list[AgentEvidence],
    *,
    page_tolerant: int = 1,
) -> CitationAudit:
    """核验回答正文中的引用是否都能在证据里定位。

    - 只声明 document：只要该文档出现在证据中即视为可定位，不校验页码；
    - 声明 document + chunk：必须精确命中同一对 ID；
    - 声明页码：与证据页码区间比对，允许 `page_tolerant` 页误差
      （模型常见的 "第 3 页" 近似表述），超差计入 `page_mismatched`；
    - 证据为空而回答含引用：全部计入 `unsupported`。
    """

    if page_tolerant < 0:
        raise ValueError("page_tolerant must not be negative")

    claims = extract_citation_claims(answer)

    audit = CitationAudit(
        total_claims=len(claims),
        supported=0,
        unsupported=[],
        page_mismatched=[],
        has_any_citation=bool(claims),
    )

    for claim in claims:
        candidates = _match_candidates(claim, evidence)

        if not candidates:
            audit.unsupported.append(claim)
            continue

        if claim.page_start is None:
            audit.supported += 1
            continue

        page_end = claim.page_end or claim.page_start

        if any(
            _page_gap(
                claim.page_start,
                page_end,
                item.page_start,
                item.page_end,
            ) <= page_tolerant
            for item in candidates
        ):
            audit.supported += 1
        else:
            audit.page_mismatched.append(claim)

    return audit


def citation_warning(count: int) -> str:
    """生成追加在回答末尾的固定警告，只追加不改写模型原文。"""

    return (
        f"\n\n⚠ 本回答含 {count} 处无法在检索证据中定位的引用，"
        "请勿直接采信。"
    )
