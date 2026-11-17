"""验证用量流水：成功与失败都记账，且记账故障不影响主流程。"""

import json
import logging
from types import SimpleNamespace

import httpx
import pytest
from openai import RateLimitError

from app.agent.llm_adapter import LLMMessage
from app.agent.llm_usage import record_llm_usage
from app.agent.openai_adapter import OpenAIAdapter


def success_response() -> SimpleNamespace:
    """构造一个最小可解析的 completed 响应。"""

    return SimpleNamespace(
        status="completed",
        output=[
            {
                "type": "message",
                "id": "msg_1",
                "role": "assistant",
                "content": [
                    {
                        "type": "output_text",
                        "text": "Answer.",
                        "annotations": [],
                    }
                ],
            }
        ],
        output_text="Answer.",
        usage=SimpleNamespace(
            input_tokens=10,
            output_tokens=5,
            total_tokens=15,
        ),
    )


class FakeClient:
    """返回预置结果或抛出预置异常。"""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.responses = self

    def create(self, **kwargs):
        outcome = self.outcomes.pop(0)

        if isinstance(outcome, BaseException):
            raise outcome

        return outcome


MESSAGES = [LLMMessage(role="user", content="hi")]


class RecordingRecorder:
    """记录传入的计量参数。"""

    def __init__(self, *, raises: bool = False):
        self.calls = []
        self.raises = raises

    def __call__(self, **kwargs):
        self.calls.append(kwargs)

        if self.raises:
            raise RuntimeError("usage table is gone")


def test_successful_call_is_recorded_with_usage():
    """成功调用必须写入 provider、model 与三项 token。"""

    recorder = RecordingRecorder()

    adapter = OpenAIAdapter(
        client=FakeClient([success_response()]),
        usage_recorder=recorder,
        retry_initial_wait=0,
    )

    adapter.generate(messages=MESSAGES, tools=[])

    assert len(recorder.calls) == 1

    call = recorder.calls[0]

    assert call["status"] == "success"
    assert call["provider"] == "openai"
    assert call["input_tokens"] == 10
    assert call["output_tokens"] == 5
    assert call["total_tokens"] == 15
    assert call["error_type"] is None
    assert call["latency_ms"] >= 0


def test_failed_call_is_recorded_as_error():
    """失败的调用同样消耗额度，必须留痕。"""

    recorder = RecordingRecorder()

    request = httpx.Request(
        "POST",
        "https://api.openai.com/v1/responses",
    )

    rate_limited = RateLimitError(
        "rate limited",
        response=httpx.Response(429, request=request),
        body=None,
    )

    adapter = OpenAIAdapter(
        client=FakeClient([rate_limited]),
        usage_recorder=recorder,
        max_retries=0,
        retry_initial_wait=0,
    )

    with pytest.raises(RateLimitError):
        adapter.generate(messages=MESSAGES, tools=[])

    assert len(recorder.calls) == 1
    assert recorder.calls[0]["status"] == "error"
    assert recorder.calls[0]["error_type"] == "RateLimitError"
    assert recorder.calls[0]["total_tokens"] == 0


def test_recorder_failure_does_not_break_generation(caplog):
    """记账炸了也必须把回答交出去。"""

    recorder = RecordingRecorder(raises=True)

    adapter = OpenAIAdapter(
        client=FakeClient([success_response()]),
        usage_recorder=recorder,
        retry_initial_wait=0,
    )

    with caplog.at_level(logging.WARNING):
        response = adapter.generate(
            messages=MESSAGES,
            tools=[],
        )

    assert response.content == "Answer."

    events = [
        json.loads(record.message)
        for record in caplog.records
        if record.name == "docurag.agent.llm"
    ]

    assert any(
        item["event"] == "llm_usage_record_failed"
        for item in events
    )


class FakeSession:
    """最小可用的 Session 替身。"""

    def __init__(self, *, commit_error: Exception | None = None):
        self.added = []
        self.committed = False
        self.rolled_back = False
        self.closed = False
        self.commit_error = commit_error

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        if self.commit_error is not None:
            raise self.commit_error

        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


def test_record_llm_usage_writes_and_commits():
    """正常路径：写入一条记录并提交。"""

    session = FakeSession()

    assert record_llm_usage(
        provider="openai",
        model="gpt-5-mini",
        input_tokens=10,
        output_tokens=5,
        total_tokens=15,
        latency_ms=12.5,
        status="success",
        request_id="req-1",
        session_factory=lambda: session,
    )

    assert session.committed
    assert session.closed

    record = session.added[0]

    assert record.request_id == "req-1"
    assert record.provider == "openai"
    assert record.model == "gpt-5-mini"
    assert record.total_tokens == 15
    assert record.status == "success"
    assert record.error_type is None


def test_record_llm_usage_swallows_connection_failure(caplog):
    """数据库不可用时只记 warning，不抛异常。"""

    def broken_factory():
        raise RuntimeError("database is down")

    with caplog.at_level(logging.WARNING):
        ok = record_llm_usage(
            provider="openai",
            model="gpt-5-mini",
            input_tokens=1,
            output_tokens=1,
            total_tokens=2,
            latency_ms=1.0,
            status="success",
            session_factory=broken_factory,
        )

    assert ok is False

    events = [
        json.loads(record.message)
        for record in caplog.records
        if record.name == "docurag.agent.usage"
    ]

    assert any(
        item["event"] == "llm_usage_record_failed"
        and item["error_type"] == "RuntimeError"
        for item in events
    )


def test_app_role_can_write_llm_usage(db_session):
    """运行时账号必须能真正写入 `llm_usage`，而不只是建出这张表。

    这条用例的由来：A5 建表后 `docurag_app` 对该表没有任何权限，
    写入直接抛 `InsufficientPrivilege`；而记账失败按设计只记 warning，
    于是**表永远是空的、接口却一切正常**。前面那些用假 Session 的单元
    测试全部通过，完全看不到这个问题——只有真实连接才能验证。
    """

    from sqlalchemy import select, text

    from app.models.llm_usage import LLMUsageRecord

    role = db_session.execute(text("select current_user")).scalar()

    allowed = db_session.execute(
        text(
            "select has_table_privilege("
            "current_user, 'llm_usage', 'INSERT')"
        )
    ).scalar()

    assert allowed is True, (
        f"{role} 对 llm_usage 没有 INSERT 权限；"
        "请在测试库执行 alembic upgrade head（ENV_FILE=.env.test）"
    )

    row = LLMUsageRecord(
        provider="openai",
        model="privilege-probe",
        input_tokens=1,
        output_tokens=1,
        total_tokens=2,
        latency_ms=1.0,
        status="success",
    )

    db_session.add(row)
    db_session.flush()

    assert db_session.execute(
        select(LLMUsageRecord.id).where(
            LLMUsageRecord.id == row.id
        )
    ).scalar() == row.id


def test_record_llm_usage_rolls_back_and_closes_on_commit_error():
    """提交失败要回滚并关闭连接，仍然不抛异常。"""

    session = FakeSession(
        commit_error=RuntimeError("connection reset"),
    )

    assert not record_llm_usage(
        provider="openai",
        model="gpt-5-mini",
        input_tokens=1,
        output_tokens=1,
        total_tokens=2,
        latency_ms=1.0,
        status="success",
        session_factory=lambda: session,
    )

    assert session.rolled_back
    assert session.closed
