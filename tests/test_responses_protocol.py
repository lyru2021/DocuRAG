"""通过真实 SDK 的模拟 HTTP 传输验证 Responses 多轮协议。"""

import json

import httpx
import pytest
from openai import OpenAI

from app.agent.llm_adapter import LLMMessage
from app.agent.llm_errors import LLMProtocolError
from app.agent.openai_adapter import OpenAIAdapter
from app.agent.research_agent import ResearchAgent
from app.agent.tool_executor import ToolExecutor
from app.agent.tool_registry import RegisteredTool, ToolRegistry
from app.agent.tool_schemas import SearchChunksArgs


def function_call(call_id, arguments='{"query":"model"}'):
    """创建保留原始参数字符串的 Provider 工具请求。"""
    return {
        "type": "function_call", "id": f"fc_{call_id}",
        "call_id": call_id, "name": "search_chunks",
        "arguments": arguments, "status": "completed",
    }


def final_message():
    """创建用户可见文本，与 reasoning 保持分离。"""
    return {
        "type": "message", "id": "msg_final", "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "Evidence found.",
                     "annotations": []}],
    }


def response_body(items, **overrides):
    """构造实际 Responses HTTP 响应体。"""
    return {
        "id": "resp_test", "object": "response", "created_at": 1,
        "model": "test-model", "status": "completed", "output": items,
        "usage": {"input_tokens": 10, "output_tokens": 5,
                  "total_tokens": 15},
        **overrides,
    }


def make_adapter(bodies, provider="openai"):
    """记录 SDK 实际发送的请求，禁止测试访问真实网络。"""
    requests = []
    pending = iter(bodies)

    def handle(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=next(pending))

    client = OpenAI(
        api_key="not-a-real-key", max_retries=0,
        base_url=("https://api.deepseek.com" if provider == "deepseek"
                  else "https://api.openai.com/v1"),
        http_client=httpx.Client(transport=httpx.MockTransport(handle)),
    )
    return OpenAIAdapter(client=client, provider=provider), requests, client


def make_agent(adapter, handler=None):
    """复用正式 Executor 的参数校验和预算。"""
    registry = ToolRegistry()
    registry.register(RegisteredTool(
        name="search_chunks", description="Search test evidence",
        args_model=SearchChunksArgs,
        handler=handler or (lambda args: [{"text": args.query}]),
    ))
    return ResearchAgent(adapter, ToolExecutor(registry))


@pytest.mark.parametrize("provider", ["openai", "deepseek"])
def test_two_tool_rounds_replay_native_items_and_results(provider, caplog):
    """两轮工具调用必须完整回放 reasoning、原始参数和成功/失败结果。"""
    reasoning = {
        "type": "reasoning", "id": "rs_first", "summary": [],
        **({"encrypted_content": "private-encrypted-state"} if provider == "openai"
           else {"content": [{"type": "reasoning_text", "text": "private-state"}]}),
    }
    first_calls = [function_call("one"), function_call("bad", "{bad json")]
    second_reasoning = {**reasoning, "id": "rs_second"}
    second_call = function_call("two", '{ "query" : "dataset" }')
    adapter, requests, client = make_adapter([
        response_body([reasoning, *first_calls]),
        response_body([second_reasoning, second_call]),
        response_body([final_message()]),
    ], provider)
    try:
        result = make_agent(adapter).run("Find evidence")
    finally:
        client.close()

    assert result.status == "completed"
    assert result.answer == "Evidence found."
    assert result.llm_calls == 3
    assert result.tool_calls == 3
    assert [r.status for r in result.tool_results] == [
        "success", "invalid_arguments", "success",
    ]
    replay = requests[1]["input"][2:]
    assert replay[:3] == [reasoning, *first_calls]
    assert [(r["type"], r["call_id"]) for r in replay[3:]] == [
        ("function_call_output", "one"), ("function_call_output", "bad"),
    ]
    assert json.loads(replay[3]["output"])["status"] == "success"
    assert json.loads(replay[4]["output"])["status"] == "invalid_arguments"
    assert requests[2]["input"][2:7] == replay
    assert requests[2]["input"][7:9] == [second_reasoning, second_call]
    assert requests[2]["input"][9]["call_id"] == "two"
    for request in requests:
        assert "previous_response_id" not in request
        if provider == "openai":
            assert request["store"] is False
            assert request["include"] == ["reasoning.encrypted_content"]
        else:
            assert "store" not in request
            assert "include" not in request
    assert "private-state" not in str(result)
    assert "private-encrypted-state" not in caplog.text
    assert "private-state" not in caplog.text


def test_mock_history_uses_explicit_calls_not_json_text():
    """Mock 与真实适配器共享结构化调用历史，不再猜测 assistant 文本。"""
    from tests.test_research_agent import build_agent, final_response, tool_response

    agent, llm = build_agent([tool_response(), final_response()])
    agent.run("Find evidence")
    assistant = llm.calls[1]["messages"][2]
    assert assistant.tool_calls[0].call_id == "call_1"
    assert assistant.content == ""


def test_assistant_json_is_never_interpreted_as_function_calls():
    """即使普通回答看起来像工具 JSON，也不能被升级为协议指令。"""
    content = '[{"call_id":"one","name":"search_chunks","arguments":{}}]'
    message = LLMMessage(role="assistant", content=content)
    assert OpenAIAdapter._convert_messages([message]) == [
        {"role": "assistant", "content": content},
    ]


@pytest.mark.parametrize("provider", ["openai", "deepseek"])
def test_no_reasoning_tool_round_and_final_answer(provider):
    """无 reasoning 的普通 Function Calling 仍然保留原始调用。"""
    call = function_call("plain")
    adapter, requests, client = make_adapter([
        response_body([call]), response_body([final_message()]),
    ], provider)
    try:
        result = make_agent(adapter).run("Search")
    finally:
        client.close()
    assert result.status == "completed"
    assert requests[1]["input"][2] == call


@pytest.mark.parametrize("provider", ["openai", "deepseek"])
@pytest.mark.parametrize("overrides", [
    {"status": "failed"}, {"status": None}, {"output": None},
    {"output": []}, {"output": [{"type": "function_call", "name": "search_chunks",
                                 "arguments": "{}"}]},
    {"output": [{"type": "function_call", "call_id": "x", "name": "search_chunks"}]},
])
def test_malformed_provider_response_is_protocol_error(overrides, provider):
    """缺少必要协议字段不能变成空回答或通用错误。"""
    adapter, _, client = make_adapter(
        [response_body([final_message()], **overrides)], provider,
    )
    try:
        with pytest.raises(LLMProtocolError):
            adapter.generate([LLMMessage(role="user", content="Search")], [])
    finally:
        client.close()


def test_incomplete_response_never_executes_partial_calls():
    """截断响应中的工具请求不能执行。"""
    adapter, requests, client = make_adapter([
        response_body([function_call("partial")], status="incomplete"),
    ])
    try:
        result = make_agent(adapter).run("Search")
    finally:
        client.close()
    assert result.status == "llm_incomplete"
    assert result.tool_calls == 0
    assert len(requests) == 1


def test_provider_state_is_private_and_cannot_cross_providers():
    """原生状态只在所属 Provider 的本次历史中流转。"""
    adapter, _, client = make_adapter([response_body([
        {"type": "reasoning", "id": "rs_private", "summary": [],
         "encrypted_content": "private-state"}, function_call("one"),
    ])])
    try:
        response = adapter.generate([LLMMessage(role="user", content="Search")], [])
        assert "private-state" not in repr(response)
        assert "private-state" not in response.model_dump_json()
        message = LLMMessage(role="assistant", tool_calls=response.tool_calls,
                             provider_state=response.provider_state)
        assert "private-state" not in message.model_dump_json()
        other, requests, other_client = make_adapter([], "deepseek")
        try:
            with pytest.raises(LLMProtocolError):
                other.generate([message], [])
            assert requests == []
        finally:
            other_client.close()
    finally:
        client.close()


@pytest.mark.parametrize("provider,reasoning", [
    ("openai", {"type": "reasoning", "summary": []}),
    ("deepseek", {"type": "reasoning", "summary": []}),
])
def test_missing_replayable_reasoning_state_is_protocol_error(provider, reasoning):
    """没有可回放内容的 reasoning 不得悄悄进入下一轮工具执行。"""
    adapter, _, client = make_adapter([
        response_body([reasoning, function_call("one")]),
    ], provider)
    try:
        result = make_agent(adapter).run("Search")
    finally:
        client.close()
    assert result.status == "llm_protocol_error"
    assert result.tool_calls == 0


def test_sdk_response_history_is_not_shared_between_requests():
    """复用适配器时，新 Agent 请求不能收到上个请求的 reasoning。"""
    reasoning = {"type": "reasoning", "id": "rs_previous", "summary": [],
                 "encrypted_content": "previous-private-state"}
    adapter, requests, client = make_adapter([
        response_body([reasoning, function_call("one")]),
        response_body([final_message()]), response_body([final_message()]),
    ])
    try:
        assert make_agent(adapter).run("First request").status == "completed"
        assert make_agent(adapter).run("Second request").status == "completed"
    finally:
        client.close()
    assert len(requests[2]["input"]) == 2
    assert "previous-private-state" not in json.dumps(requests[2])


@pytest.mark.parametrize("failure", ["unknown_tool", "execution_error"])
def test_tool_failure_reaches_provider_with_original_call_id(failure):
    """错误结果必须关联原调用，让模型能够继续回答。"""
    call = function_call("failed")
    if failure == "unknown_tool":
        call["name"] = "not_registered"
    adapter, requests, client = make_adapter([
        response_body([call]), response_body([final_message()]),
    ])
    def fail(args):
        raise RuntimeError("private exception text")

    agent = make_agent(adapter, handler=fail if failure == "execution_error" else None)
    try:
        result = agent.run("Search")
    finally:
        client.close()
    assert result.status == "completed"
    output = requests[1]["input"][3]
    assert output["call_id"] == "failed"
    assert json.loads(output["output"])["status"] == failure
    assert "private exception text" not in output["output"]


def test_smoke_script_does_not_call_provider_by_default(monkeypatch, capsys):
    """即使机器有密钥，默认命令也不会创建模型客户端。"""
    from scripts.smoke_responses_protocol import main

    def forbidden(**kwargs):
        pytest.fail("default smoke command attempted an API call")

    monkeypatch.setattr("app.agent.openai_adapter.OpenAIAdapter", forbidden)
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-real-key")
    assert main([]) == 0
    assert "No model called" in capsys.readouterr().out


def test_native_assistant_message_and_reasoning_keep_provider_order():
    """同轮普通文本和工具调用并存时，保留原生消息，不重复或丢项。"""
    reasoning = {"type": "reasoning", "id": "rs_mixed", "summary": [],
                 "encrypted_content": "private-state"}
    text = final_message()
    call = function_call("mixed")
    adapter, requests, client = make_adapter([
        response_body([reasoning, text, call]), response_body([final_message()]),
    ])
    try:
        assert make_agent(adapter).run("Search").status == "completed"
    finally:
        client.close()
    assert requests[1]["input"][2:5] == [reasoning, text, call]
    assert requests[1]["input"][5]["call_id"] == "mixed"
