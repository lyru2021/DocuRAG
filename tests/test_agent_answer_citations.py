"""验证回答正文的引用解析与核验规则。

这一层不依赖数据库与模型，专门锁死"哪些写法算引用、算不算可定位"。
"""

import pytest

from app.agent.answer_citations import (
    audit_answer_citations,
    citation_warning,
    extract_citation_claims,
)
from app.agent.evidence import AgentEvidence


def make_evidence(
    document_id: int,
    chunk_id: int,
    page_start: int,
    page_end: int,
) -> AgentEvidence:
    """构造一条页码区间可控的测试证据。"""

    return AgentEvidence(
        document_id=document_id,
        chunk_id=chunk_id,
        title="Citation Audit Paper",
        page_start=page_start,
        page_end=page_end,
        content="retrieved evidence content",
    )


def test_extracts_document_chunk_and_page_from_one_sentence():
    """同一句内的三段引用应合并为一条声明，而不是拆成三条。"""

    claims = extract_citation_claims(
        "According to document 31, chunk 5, page 3, this holds."
    )

    assert len(claims) == 1

    claim = claims[0]

    assert claim.document_id == 31
    assert claim.chunk_id == 5
    assert claim.page_start == 3
    assert claim.page_end == 3
    assert claim.span[0] < claim.span[1]


def test_extracts_alternate_document_forms():
    """document_id= / Document ID= / 文档 三种写法都必须识别。"""

    answer = (
        "见 document_id=31，另见 Document ID=32，"
        "以及文档 33 的结论。"
    )

    document_ids = [
        claim.document_id
        for claim in extract_citation_claims(answer)
    ]

    assert document_ids == [31, 32, 33]


def test_chinese_page_range_is_parsed():
    """中文页码区间 "第 3-4 页" 应解析为闭区间。"""

    claims = extract_citation_claims("文档 32 第 3-4 页给出了消融结果。")

    assert len(claims) == 1

    assert claims[0].document_id == 32
    assert claims[0].page_start == 3
    assert claims[0].page_end == 4


def test_document_only_claim_skips_page_check():
    """只声明文档时不校验页码，只要该文档在证据中出现即可。"""

    audit = audit_answer_citations(
        "document 31 proves it.",
        [make_evidence(31, 1, 3, 4)],
    )

    assert audit.total_claims == 1
    assert audit.supported == 1
    assert audit.unsupported == []
    assert audit.page_mismatched == []


def test_chunk_must_match_declared_document():
    """文档正确但 chunk 不属于该文档时，引用不可定位。"""

    audit = audit_answer_citations(
        "document 31, chunk 999 states it.",
        [make_evidence(31, 1, 3, 3)],
    )

    assert audit.supported == 0
    assert len(audit.unsupported) == 1
    assert audit.unsupported[0].chunk_id == 999


def test_page_within_tolerance_is_supported():
    """证据覆盖 4-5 页时，声明第 6 页属于近似表述，不报警。"""

    audit = audit_answer_citations(
        "According to document 31, page 6 contains it.",
        [make_evidence(31, 1, 4, 5)],
    )

    assert audit.supported == 1
    assert audit.page_mismatched == []


def test_page_out_of_tolerance_is_flagged():
    """证据覆盖 4-5 页时，声明第 9 页必须计入 page_mismatched。"""

    audit = audit_answer_citations(
        "According to document 31, page 9 contains it.",
        [make_evidence(31, 1, 4, 5)],
    )

    assert audit.supported == 0
    assert len(audit.page_mismatched) == 1
    assert audit.page_mismatched[0].page_start == 9


def test_page_tolerance_can_be_disabled():
    """严格模式下相邻页不再算命中。"""

    audit = audit_answer_citations(
        "According to document 31, page 6 contains it.",
        [make_evidence(31, 1, 5, 5)],
        page_tolerant=0,
    )

    assert len(audit.page_mismatched) == 1


def test_empty_evidence_marks_every_claim_unsupported():
    """没有任何证据时，回答里的每条引用都不可定位。"""

    audit = audit_answer_citations(
        "document 31 and document 32 both agree.",
        [],
    )

    assert audit.total_claims == 2
    assert audit.supported == 0
    assert len(audit.unsupported) == 2
    assert audit.has_any_citation is True


def test_answer_without_citation_is_not_flagged():
    """不含引用的回答不应被降级。"""

    audit = audit_answer_citations(
        "No verified evidence was found.",
        [],
    )

    assert audit.total_claims == 0
    assert audit.has_any_citation is False
    assert audit.unsupported == []
    assert audit.page_mismatched == []


def test_sentence_boundary_keeps_claims_separate():
    """跨句的页码不应被拼到上一句的文档上。"""

    claims = extract_citation_claims(
        "document 31 is strong. Page 12 has details."
    )

    assert len(claims) == 2
    assert claims[0].document_id == 31
    assert claims[1].document_id is None
    assert claims[1].page_start == 12


def test_duplicate_reference_counted_once():
    """重复书写同一处引用不应放大计数。"""

    claims = extract_citation_claims(
        "document 31 and document 31 again"
    )

    assert len(claims) == 1


def test_chapter_number_is_not_treated_as_page():
    """「第31章」是章节而不是页码。"""

    assert extract_citation_claims("第31章讨论了该问题。") == []


def test_rejects_negative_tolerance():
    """容差为负数属于调用错误，必须显式失败。"""

    with pytest.raises(ValueError):
        audit_answer_citations("document 31", [], page_tolerant=-1)


def test_citation_warning_mentions_count():
    """提示语必须带上不可定位引用的数量，便于前端直接展示。"""

    warning = citation_warning(2)

    assert "2 处" in warning
    assert "请勿直接采信" in warning
