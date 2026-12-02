from app.agent.evidence import collect_evidence
from app.agent.answer_citations import audit_answer_citations
from app.agent.tool_executor import ToolExecutionResult


def row(i, doc=1, page=1, content=None):
    return dict(document_id=doc, chunk_id=i, title='paper', page_start=page, page_end=page, content=content or str(i))


def result(rows, name='search_chunks'):
    return ToolExecutionResult(call_id='x', name=name, status='success', output=rows, elapsed_ms=0)


def test_unverified_page_diversity_does_not_evict_earlier_same_page_evidence():
    early = [row(i) for i in range(1, 11)]
    answer = 'doc 1, chunk 2, page 1'
    selected = collect_evidence([result(early), result([row(11, page=3)])])
    assert {(x.document_id, x.chunk_id) for x in selected} == {(1, i) for i in range(1, 11)}
    assert audit_answer_citations(answer, selected, page_tolerant=0).supported == 1


def test_exact_read_replaces_conflicting_earlier_search_payload():
    prior = [row(1, page=1, content='unconfirmed')]+[row(i) for i in range(2, 11)]
    exact = row(1, page=7, content='verified')
    ev = collect_evidence([result(prior), result(exact, 'get_evidence')])
    item = next(x for x in ev if x.chunk_id == 1)
    assert (item.page_start, item.content) == (7, 'verified')
    assert audit_answer_citations('doc 1, chunk 1, page 7', ev, page_tolerant=0).supported == 1


def test_exact_at_capacity_replaces_only_unverified_and_is_protected():
    initial = [row(i, page=1) for i in range(1, 11)]
    ev = collect_evidence([result(initial), result(row(11, doc=2, page=2), 'get_evidence'), result([row(12, doc=3, page=3)])])
    assert len(ev) == 10 and {(x.document_id, x.chunk_id) for x in ev} >= {(2,11)}
    assert (3,12) not in {(x.document_id,x.chunk_id) for x in ev}


def test_multidocument_and_duplicate_keeps_first_candidates():
    initial = [row(i,doc=1) for i in range(1, 6)] + [row(i,doc=2) for i in range(6, 11)]
    ev = collect_evidence([result(initial), result([initial[0], row(11,doc=3)])])
    assert len(ev)==10 and {x.document_id for x in ev}=={1,2}
    assert len({(x.document_id,x.chunk_id) for x in ev})==10


def test_fixed_input_is_stable_but_search_order_is_evidence_priority():
    items=[row(i) for i in range(1,12)]
    a=[(x.document_id,x.chunk_id) for x in collect_evidence([result(items)])]
    assert a == [(x.document_id,x.chunk_id) for x in collect_evidence([result(items)])]
    assert a != [(x.document_id,x.chunk_id) for x in collect_evidence([result(list(reversed(items)))])]
