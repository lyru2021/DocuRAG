"""验证模型调用的重试边界：只重试可自愈故障，且退避可关闭。"""

import json
import logging
from types import SimpleNamespace

import httpx
import pytest
from openai import (
    AuthenticationError,
    BadRequestError,
    InternalServerError,
    RateLimitError,
)

from app.agent.llm_adapter import LLMMessage
from app.agent.openai_adapter import OpenAIAdapter


def http_response(status_code: int) -> httpx.Response:
    """构造带 request 的响应，openai 异常要求它存在。"""

    request = httpx.Request(
        "POST",
        "https://api.openai.com/v1/responses",
    )

    return httpx.Response(
        status_code,
        request=request,
        json={"error": {"message": "stub"}},
    )


def rate_limit_error() -> RateLimitError:
    """429：可重试。"""

    return RateLimitError(
        "rate limited",
        response=http_response(429),
        body=None,
    )


def provider_error() -> InternalServerError:
    """5xx：可重试。"""

    return InternalServerError(
        "server error",
        response=http_response(500),
        body=None,
    )


def bad_request_error() -> BadRequestError:
    """400：确定性失败，不得重试。"""

    return BadRequestError(
        "bad request",
        response=http_response(400),
        body=None,
    )


def auth_error() -> AuthenticationError:
    """401：确定性失败，不得重试。"""

    return AuthenticationError(
        "invalid key",
        response=http_response(401),
        body=None,
    )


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
    """按顺序返回预置结果，不访问网络。"""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0
        self.responses = self

    def create(self, **kwargs):
        self.calls += 1

        if not self.outcomes:
            raise AssertionError(
                "adapter issued more attempts than expected"
            )

        outcome = self.outcomes.pop(0)

        if isinstance(outcome, BaseException):
            raise outcome

        return outcome


def make_adapter(outcomes, *, max_retries=3):
    """退避设为 0，避免测试真的等待。"""

    client = FakeClient(outcomes)

    adapter = OpenAIAdapter(
        client=client,
        max_retries=max_retries,
        retry_initial_wait=0,
    )

    return adapter, client


def llm_call_events(caplog):
    """取出本模块产生的结构化调用日志。"""

    return [
        json.loads(record.message)
        for record in caplog.records
        if record.name == "docurag.agent.llm"
    ]


MESSAGES = [LLMMessage(role="user", content="hi")]


def test_rate_limit_is_retried_until_exhausted(caplog):
    """429 连续失败：尝试 max_retries + 1 次后抛出原异常。"""

    adapter, client = make_adapter(
        [rate_limit_error() for _ in range(10)],
    )

    with caplog.at_level(logging.INFO):
        with pytest.raises(RateLimitError):
            adapter.generate(messages=MESSAGES, tools=[])

    # 3 次重试 = 4 次尝试，不是 3 次。
    assert client.calls == 4

    events = [
        item
        for item in llm_call_events(caplog)
        if item["event"] == "llm_call"
    ]

    assert [item["attempt"] for item in events] == [1, 2, 3, 4]
    assert all(item["status"] == "error" for item in events)
    assert all(
        item["error_type"] == "RateLimitError"
        for item in events
    )


def test_retry_stops_once_provider_recovers(caplog):
    """第三次成功时不得继续重试。"""

    adapter, client = make_adapter([
        rate_limit_error(),
        provider_error(),
        success_response(),
    ])

    with caplog.at_level(logging.INFO):
        response = adapter.generate(
            messages=MESSAGES,
            tools=[],
        )

    assert response.content == "Answer."
    assert client.calls == 3

    events = [
        item
        for item in llm_call_events(caplog)
        if item["event"] == "llm_call"
    ]

    assert [item["status"] for item in events] == [
        "error",
        "error",
        "success",
    ]


def test_bad_request_is_not_retried():
    """400 是确定性错误，重试只会重复消耗配额。"""

    adapter, client = make_adapter([bad_request_error()])

    with pytest.raises(BadRequestError):
        adapter.generate(messages=MESSAGES, tools=[])

    assert client.calls == 1


def test_authentication_failure_is_not_retried():
    """401 重试三次只会把 401 拖成 4 倍耗时。"""

    adapter, client = make_adapter([auth_error()])

    with pytest.raises(AuthenticationError):
        adapter.generate(messages=MESSAGES, tools=[])

    assert client.calls == 1


def test_non_provider_exception_is_not_retried():
    """解析期的编程错误不该被当成网络抖动重试。"""

    adapter, client = make_adapter([ValueError("boom")])

    with pytest.raises(ValueError):
        adapter.generate(messages=MESSAGES, tools=[])

    assert client.calls == 1


def test_zero_retries_means_single_attempt():
    """max_retries=0 时必须只尝试一次。"""

    adapter, client = make_adapter(
        [rate_limit_error()],
        max_retries=0,
    )

    with pytest.raises(RateLimitError):
        adapter.generate(messages=MESSAGES, tools=[])

    assert client.calls == 1


def test_negative_retries_rejected():
    """负重试次数是配置错误，必须显式拒绝。"""

    with pytest.raises(ValueError):
        OpenAIAdapter(client=FakeClient([]), max_retries=-1)
