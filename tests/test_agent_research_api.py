"""验证 `/agent/research` 的装配、降级与异常映射。"""

from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from app.agent.fact_extractor import FactExtractor
from app.api.agent_research import get_fact_extractor
from app.models.document import Chunk, Document


MOCK_DEGRADED_REASON = "mock_provider_no_fact_extraction"


def create_paper(db_session, title, content):
    """创建一篇可用于关键词检索的已解析论文。"""

    document = Document(
        title=title,
        filename=f"{title}.pdf",
        parse_status="parsed",
    )
    db_session.add(document)
    db_session.flush()

    chunk = Chunk(
        document_id=document.id,
        chunk_index=0,
        content=content,
        start_char=0,
        end_char=len(content),
        page_start=2,
        page_end=3,
    )
    db_session.add(chunk)
    db_session.commit()

    return document, chunk


def make_pair(db_session):
    """创建两篇含 "model" 关键词的论文，并返回引用它们的问题。"""

    first, _ = create_paper(
        db_session,
        "First Paper",
        "The proposed model uses dynamic graph networks.",
    )
    second, _ = create_paper(
        db_session,
        "Second Paper",
        "This model relies on spectrogram features.",
    )

    question = (
        "Compare the detection methods in "
        f"document {first.id} and document {second.id}."
    )

    return question, first, second


def test_research_returns_matrix_and_steps(client, db_session):
    """正常路径必须返回两行矩阵与完整步骤链。"""

    question, first, second = make_pair(db_session)

    response = client.post(
        "/agent/research",
        json={"question": question},
    )

    assert response.status_code == 200

    body = response.json()

    # 有候选原文、但没有通过引文核验的事实 -> partial_evidence。
    assert body["status"] == "partial_evidence"

    assert [
        row["document_id"]
        for row in body["evidence_matrix"]
    ] == [first.id, second.id]

    steps = [step["step"] for step in body["steps"]]

    assert steps[:2] == ["plan", "retrieve:T1"]
    assert "retrieve:T2" in steps
    assert "classify_fields" in steps
    assert "matrix" in steps
    assert steps[-1] == "answer"


def test_research_degrades_under_mock_provider(client, db_session):
    """默认 Mock 配置下必须返回 200 并明确标注未做事实抽取。"""

    question, _, _ = make_pair(db_session)

    response = client.post(
        "/agent/research",
        json={"question": question},
    )

    assert response.status_code == 200

    body = response.json()

    assert body["degraded_reason"] == MOCK_DEGRADED_REASON
    assert "未执行事实抽取" in body["answer"]

    # 没有任何事实，就不该出现已核验字段。
    assert all(
        row["quote_verified_facts"] == []
        for row in body["evidence_matrix"]
    )

    assert body["usage"]["total_tokens"] == 0


def test_research_returns_422_when_planning_fails(client):
    """问题无法转成检索计划时属于客户端错误，不能返回 500。"""

    response = client.post(
        "/agent/research",
        json={"question": "Compare two papers"},
    )

    assert response.status_code == 422

    detail = response.json()["detail"]

    assert detail["error"] == "planning_failed"
    assert detail["answer"]
    assert detail["request_id"]

    # 不得把 Python 堆栈暴露给调用方。
    assert "Traceback" not in response.text


def test_research_requires_api_key(monkeypatch):
    """路由必须在鉴权 tuple 内：无密钥应返回 401。"""

    from fastapi.testclient import TestClient

    from app.main import app

    monkeypatch.setattr(
        "app.core.auth.get_settings",
        lambda: SimpleNamespace(
            AUTH_ENABLED=True,
            DOCURAG_API_KEY=SecretStr("test-secret-key"),
            APP_ENV="test",
        ),
    )

    with TestClient(app) as anonymous:
        response = anonymous.post(
            "/agent/research",
            json={"question": "Compare two papers"},
        )

    assert response.status_code == 401


class FakeExtractor:
    """替身：只记录调用，不产生任何事实。"""

    def __init__(self):
        self.calls = []

    def extract(self, question, evidence):
        self.calls.append((question, len(evidence)))

        return SimpleNamespace(
            verifications=[],
            input_tokens=30,
            output_tokens=12,
            total_tokens=42,
            latency_ms=1.5,
        )


def test_research_uses_fact_extractor_when_available(
    client,
    db_session,
):
    """注入真实能力时不得再标注降级，且用量必须来自抽取器。"""

    from app.main import app

    question, _, _ = make_pair(db_session)
    fake = FakeExtractor()

    app.dependency_overrides[get_fact_extractor] = lambda: fake

    try:
        response = client.post(
            "/agent/research",
            json={"question": question},
        )
    finally:
        app.dependency_overrides.pop(get_fact_extractor, None)

    assert response.status_code == 200

    body = response.json()

    assert body["degraded_reason"] is None
    assert fake.calls
    assert body["usage"]["total_tokens"] >= 42


def test_fact_extractor_disabled_for_mock_provider(monkeypatch):
    """Mock 适配器返回自然语言，不能交给事实抽取器。"""

    monkeypatch.setattr(
        "app.api.agent_research.get_settings",
        lambda: SimpleNamespace(LLM_PROVIDER="mock"),
    )

    assert get_fact_extractor(llm=object()) is None


def test_fact_extractor_enabled_for_real_provider(monkeypatch):
    """真实 provider 下必须启用事实抽取。"""

    monkeypatch.setattr(
        "app.api.agent_research.get_settings",
        lambda: SimpleNamespace(LLM_PROVIDER="deepseek"),
    )

    extractor = get_fact_extractor(llm=object())

    assert isinstance(extractor, FactExtractor)


@pytest.mark.parametrize(
    "question",
    ["", "   "],
)
def test_research_rejects_blank_question(client, question):
    """空问题由请求模型直接拒绝，不进入工作流。"""

    response = client.post(
        "/agent/research",
        json={"question": question},
    )

    assert response.status_code == 422
