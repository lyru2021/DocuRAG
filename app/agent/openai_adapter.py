"""使用 OpenAI Responses API 实现可替换的 Function Calling 适配器。"""

import json
import logging
from copy import deepcopy
from time import perf_counter

from openai import (
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    OpenAI,
    RateLimitError,
)
from pydantic import BaseModel, ValidationError
from tenacity import (
    Retrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
    wait_none,
)

from app.agent.llm_adapter import (
    LLMMessage,
    LLMResponse,
    LLMUsage,
    ProviderState,
)
from app.agent.tool_schemas import ToolCall
from app.agent.llm_errors import (
    LLMIncompleteError,
    LLMProtocolError,
    LLMRefusalError,
)
from app.core.logging_config import ensure_stream_handler
from app.core.request_logging import request_id_context


logger = ensure_stream_handler(
    logging.getLogger("docurag.agent.llm")
)

# 这些 4xx 是确定性错误：重试只会重复失败并浪费配额。
NON_RETRYABLE_STATUS_ERRORS = (
    AuthenticationError,
    BadRequestError,
)


def is_retryable_llm_error(exc: BaseException) -> bool:
    """判断一次模型调用失败是否值得重试。

    只重试「可能自愈」的故障：限流、超时、5xx。
    认证失败、参数错误等 4xx 重试多少次都是同样的结果，
    必须在第一次就抛出去——否则会把 401 拖成 4 倍耗时。
    """

    if isinstance(exc, NON_RETRYABLE_STATUS_ERRORS):
        return False

    if isinstance(exc, RateLimitError):
        return True

    if isinstance(exc, APITimeoutError):
        return True

    if isinstance(exc, APIStatusError):
        return exc.status_code >= 500

    return False


class OpenAIAdapter:
    """将项目内部消息转换为 Responses API 请求与响应。"""

    provider = "openai"

    def __init__(
        self,
        *,
        model: str = "gpt-5-mini",
        api_key: str | None = None,
        timeout: float = 30.0,
        base_url: str | None = None,
        provider: str = "openai",
        client=None,
        max_retries: int = 3,
        retry_initial_wait: float = 0.5,
        usage_recorder=None,
    ):
        """初始化兼容 Responses API 的模型客户端。

        `max_retries` 是本适配器自己的重试次数（总尝试次数 +1）。
        构造 SDK 客户端时仍显式 `max_retries=0`：两层重试会相乘，
        实际请求量变成 4×4，且日志里看不出是哪一层在重试。
        """

        if max_retries < 0:
            raise ValueError("max_retries must not be negative")

        if retry_initial_wait < 0:
            raise ValueError(
                "retry_initial_wait must not be negative"
            )

        self.provider = provider
        self.model = model
        self.max_retries = max_retries
        self.retry_initial_wait = retry_initial_wait
        self.usage_recorder = usage_recorder

        if client is not None:
            self.client = client
        else:
            kwargs = {
                "api_key": api_key,
                "timeout": timeout,
                "max_retries": 0,
            }

            if base_url is not None:
                kwargs["base_url"] = base_url

            self.client = OpenAI(**kwargs)

    def _wait_strategy(self):
        """指数退避 + jitter；初始等待为 0 时完全关闭退避。"""

        if self.retry_initial_wait <= 0:
            return wait_none()

        return wait_exponential_jitter(
            # tenacity 9.x 用 multiplier 取代了 initial（后者已废弃）。
            multiplier=self.retry_initial_wait,
            max=8.0,
            jitter=self.retry_initial_wait,
        )

    def _create_response(
        self,
        *,
        input_items: list[dict],
        tools: list[dict],
        options: dict,
    ):
        """调用 provider，并只对可自愈故障重试。

        每次尝试都记一条 `event=llm_call`，字段对齐
        `tool_executor` 的 `agent_tool_call`，外加 `attempt`。
        """

        retrying = Retrying(
            stop=stop_after_attempt(self.max_retries + 1),
            wait=self._wait_strategy(),
            retry=retry_if_exception(is_retryable_llm_error),
            reraise=True,
        )

        for attempt in retrying:
            attempt_number = attempt.retry_state.attempt_number
            attempt_start = perf_counter()
            response = None

            # 必须用 `with attempt:` 捕获异常，tenacity 才能拿到异常信息
            # 并判断是否重试；直接把异常抛出 for 循环会让重试静默失效。
            with attempt:
                try:
                    response = self.client.responses.create(
                        model=self.model,
                        input=input_items,
                        tools=tools,
                        **options,
                    )
                except Exception as exc:
                    self._log_llm_call(
                        status="error",
                        attempt=attempt_number,
                        duration_ms=(
                            perf_counter() - attempt_start
                        ) * 1000,
                        error_type=type(exc).__name__,
                    )

                    raise

                self._log_llm_call(
                    status="success",
                    attempt=attempt_number,
                    duration_ms=(
                        perf_counter() - attempt_start
                    ) * 1000,
                )

            if response is not None:
                return response

        # 仅在 stop_after_attempt(0) 这类非法配置下可达。
        raise LLMProtocolError("provider call was never attempted")

    def _log_llm_call(
        self,
        *,
        status: str,
        attempt: int,
        duration_ms: float,
        error_type: str | None = None,
    ) -> None:
        """记录单次尝试，不记录 prompt 与响应正文。"""

        logger.info(
            json.dumps(
                {
                    "event": "llm_call",
                    "request_id": request_id_context.get(),
                    "call_id": None,
                    "provider": self.provider,
                    "model": self.model,
                    "status": status,
                    "duration_ms": round(duration_ms, 2),
                    "error_type": error_type,
                    "attempt": attempt,
                },
                ensure_ascii=False,
            )
        )

    def _record_usage(
        self,
        *,
        status: str,
        usage: LLMUsage | None = None,
        latency_ms: float = 0.0,
        error_type: str | None = None,
    ) -> None:
        """在返回结果前写一条用量流水。

        记账失败只记 warning：LLM 调用不能因为计量失败而失败。
        """

        if self.usage_recorder is None:
            return

        try:
            self.usage_recorder(
                provider=self.provider,
                model=self.model,
                input_tokens=usage.input_tokens if usage else 0,
                output_tokens=usage.output_tokens if usage else 0,
                total_tokens=usage.total_tokens if usage else 0,
                latency_ms=latency_ms,
                status=status,
                error_type=error_type,
                request_id=request_id_context.get(),
            )
        except Exception as exc:  # noqa: BLE001 - 计量绝不向上传播
            logger.warning(
                json.dumps(
                    {
                        "event": "llm_usage_record_failed",
                        "request_id": request_id_context.get(),
                        "provider": self.provider,
                        "model": self.model,
                        "status": status,
                        "error_type": type(exc).__name__,
                    },
                    ensure_ascii=False,
                )
            )

    @staticmethod
    def _convert_messages(
        messages: list[LLMMessage], *, provider: str = "openai",
    ) -> list[dict]:
        """按显式类型回放历史，普通 assistant 文本始终只是文本。"""

        converted = []

        for message in messages:
            if message.provider_state is not None:
                if (
                    message.role != "assistant"
                    or message.provider_state.provider != provider
                ):
                    raise LLMProtocolError("incompatible provider history")
                converted.extend(deepcopy(message.provider_state.items))
                continue

            if message.role == "tool":
                if not message.tool_call_id:
                    raise LLMProtocolError("tool result requires call_id")
                converted.append({
                    "type": "function_call_output",
                    "call_id": message.tool_call_id,
                    "output": message.content,
                })
                continue

            if message.tool_calls:
                if message.role != "assistant":
                    raise LLMProtocolError("tool calls require assistant role")
                if message.content:
                    converted.append({"role": "assistant", "content": message.content})
                for call in message.tool_calls:
                    converted.append({
                        "type": "function_call",
                        "call_id": call.call_id,
                        "name": call.name,
                        "arguments": json.dumps(call.arguments, ensure_ascii=False),
                    })
                continue

            converted.append({
                "role": message.role,
                "content": message.content,
            })

        return converted

    def generate(
        self,
        messages: list[LLMMessage],
        tools: list[dict] | None,
    ) -> LLMResponse:
        """调用真实模型并解析文本、工具请求及用量。

        ``tools=None`` 表示不向 Provider 提供任何工具（收尾作答场景）；
        SDK 对 ``tools=None`` 的处理与缺省一致，模型无法发起工具调用。

        成功与失败都会写一条 `llm_usage` 流水：失败的调用同样消耗额度
        （限流重试、超时、截断都会计入 provider 账单），只记成功会导致
        成本被系统性低估。
        """

        start = perf_counter()

        # OpenAI 无状态回放需要可续接的加密 reasoning；DeepSeek 不支持这些参数，
        # 其原生 reasoning.content 会作为输出项随完整历史回传。
        options = {}
        if self.provider == "openai":
            options = {"store": False, "include": ["reasoning.encrypted_content"]}

        input_items = self._convert_messages(
            messages,
            provider=self.provider,
        )

        try:
            response = self._create_response(
                input_items=input_items,
                tools=tools,
                options=options,
            )

            result = self._parse_response(response, start)

        except Exception as exc:
            self._record_usage(
                status="error",
                latency_ms=(perf_counter() - start) * 1000,
                error_type=type(exc).__name__,
            )

            raise

        self._record_usage(
            status="success",
            usage=result.usage,
            latency_ms=(perf_counter() - start) * 1000,
        )

        return result

    def _parse_response(self, response, start: float) -> LLMResponse:
        """把 provider 原始响应转换成本项目的标准响应。

        `start` 是本次 `generate()` 的开始时间：`latency_ms` 报告的是
        用户实际等待时长（含重试退避），不是最后一次尝试的耗时。
        """

        elapsed_ms = (perf_counter() - start) * 1000

        # 状态验证必须发生在解析工具调用之前。
        status = getattr(response, "status", None)

        if status == "incomplete":
            raise LLMIncompleteError(
                "provider response is incomplete"
            )

        if status in {"failed", "cancelled", "in_progress", "queued"}:
            raise LLMProtocolError(
                f"provider response is not completed: {status}"
            )

        if status != "completed":
            raise LLMProtocolError(
                f"unexpected provider response status: {status}"
            )

        output = getattr(response, "output", None)
        if not isinstance(output, list):
            raise LLMProtocolError("provider output must be a list")

        # SDK 对兼容 Provider 的扩展字段使用 extra 保存；model_dump 会保留
        # DeepSeek reasoning.content，避免按 OpenAI 的字段白名单裁掉它。
        items = []
        for item in output:
            if isinstance(item, BaseModel):
                payload = item.model_dump(mode="json", exclude_none=True)
            elif isinstance(item, dict):
                payload = deepcopy(item)
            else:
                raise LLMProtocolError("invalid provider output item")
            if not isinstance(payload.get("type"), str):
                raise LLMProtocolError("provider output item requires type")
            if payload["type"] == "reasoning":
                if self.provider == "openai":
                    if not payload.get("id") or not payload.get("encrypted_content"):
                        raise LLMProtocolError("OpenAI reasoning is not replayable")
                elif not payload.get("content"):
                    raise LLMProtocolError("DeepSeek reasoning is not replayable")
            items.append(payload)

        # 拒绝回答可能位于 message.content 的结构化输出中。
        for item in items:
            if item["type"] != "message":
                continue

            for part in item.get("content", []) or []:
                if isinstance(part, dict) and part.get("type") == "refusal":
                    raise LLMRefusalError(
                        "provider refused the request"
                    )

        calls = []

        for item in items:
            if item["type"] != "function_call":
                continue

            if not isinstance(item.get("arguments"), str):
                raise LLMProtocolError("function call requires argument string")
            try:
                arguments = json.loads(item["arguments"])
            except (TypeError, ValueError):
                # 保留非法参数为可验证的结构，交由后端拒绝。
                arguments = {"_invalid_json": item["arguments"]}

            if not isinstance(arguments, dict):
                arguments = {"_invalid_arguments": arguments}

            try:
                call = ToolCall(
                    call_id=item.get("call_id"),
                    name=item.get("name"),
                    arguments=arguments,
                )
            except ValidationError:
                raise LLMProtocolError("invalid function call identity") from None
            calls.append(call)

        usage = getattr(response, "usage", None)

        normalized_usage = LLMUsage(
            input_tokens=usage.input_tokens if usage else 0,
            output_tokens=usage.output_tokens if usage else 0,
            total_tokens=usage.total_tokens if usage else 0,
        )

        if calls:
            return LLMResponse(
                response_type="tool_calls",
                tool_calls=calls,
                provider=self.provider,
                model=self.model,
                usage=normalized_usage,
                latency_ms=elapsed_ms,
                provider_state=ProviderState(provider=self.provider, items=items),
            )

        content = getattr(response, "output_text", None)
        if not isinstance(content, str) or not content.strip():
            raise LLMProtocolError("provider returned no final text or function calls")

        return LLMResponse(
            response_type="final_answer",
            content=content,
            provider=self.provider,
            model=self.model,
            usage=normalized_usage,
            latency_ms=elapsed_ms,
        )
