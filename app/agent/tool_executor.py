"""验证并执行白名单工具，记录状态和限制输出大小。"""
import logging
import json
from dataclasses import dataclass
from time import perf_counter
from typing import Any, Literal

from pydantic import ValidationError

from app.agent.tool_registry import (
    ToolRegistry,
    UnknownToolError,
)
from app.agent.tool_schemas import ToolCall
from app.core.logging_config import ensure_stream_handler
from app.core.request_logging import request_id_context


# uvicorn 只配置自己的 logger，root 停在 WARNING。
# 不挂 handler 的话，工具审计日志在生产环境会被整条丢弃。
logger = ensure_stream_handler(
    logging.getLogger("docurag.agent.tools")
)

@dataclass(frozen=True)
class ToolExecutionResult:
    """统一表示一次工具调用的实际执行结果。"""

    call_id: str
    name: str
    status: Literal[
        "success",
        "unknown_tool",
        "invalid_arguments",
        "limit_exceeded",
        "execution_error",
        "output_too_large",
        "duplicate_call_id",
    ]
    output: Any | None
    elapsed_ms: float
    error_type: str | None = None


class ToolExecutor:
    """仅运行注册表中的工具，限制单次对话调用数量。

    预算按「模型提出的工具调用」计数，而不是按内部实现计数：
    `search_chunks` 的 `mode="hybrid"` 内部会同时跑 literal 与 FTS 两个
    Retriever，但 `call_count` 只递增 1 次。所以不要把内部 Retriever
    注册成独立工具——那会放大预算，也会让模型绕过白名单直接选检索后端。
    """

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        max_calls: int = 5,
        max_output_chars: int = 10000,
        trace_sink: Any | None = None,
    ):
        if max_calls < 1:
            raise ValueError("max_calls must be positive")

        if max_output_chars < 1:
            raise ValueError(
                "max_output_chars must be positive"
            )

        self.registry = registry
        self.max_calls = max_calls
        self.max_output_chars = max_output_chars
        self.call_count = 0
        self._seen_call_ids: set[str] = set()
        # 评估层可选最小遥测。默认 None：不执行任何遥测代码，行为与
        # 原来完全一致。开启时也只做旁路记录，绝不改变工具执行结果。
        self.trace_sink = trace_sink

    def execute(self, call: ToolCall) -> ToolExecutionResult:
        """验证工具名称、参数、预算，再执行注册的 Handler。

        配置 ``trace_sink`` 时，在返回前旁路记录一次工具调用遥测。
        遥测为可选旁路：任何异常都在 sink 内部吞掉，且这里再兜一层，
        保证遥测故障绝不会把一次检索变成 ``execution_error``。
        """
        from app.evaluation.agent_quality.retrieval_trace import current_binding, trace_context
        binding = current_binding()
        if binding is not None and binding.collector.enabled:
            with trace_context(binding.collector, binding.run_id, binding.case_id, call.call_id):
                result = self._execute(call)
                try:
                    (self.trace_sink or binding.collector.sink).on_tool(call, result)
                except Exception:
                    pass
            return result
        result = self._execute(call)
        if self.trace_sink is not None:
            try:
                self.trace_sink.on_tool(call, result)
            except Exception:
                pass
        return result

    def _execute(self, call: ToolCall) -> ToolExecutionResult:
        """原始执行逻辑（预算校验 / 参数校验 / Handler 调用 / 序列化）。"""

        start = perf_counter()

        if self.call_count >= self.max_calls:
            return self._result(
                call,
                "limit_exceeded",
                start,
            )

        # 重复调用不会再次执行 Handler。
        if call.call_id in self._seen_call_ids:
            return self._result(
                call,
                "duplicate_call_id",
                start,
            )

        # 首次调用无论是否合法，都占用调用预算。
        self._seen_call_ids.add(call.call_id)
        self.call_count += 1

        try:
            tool = self.registry.get(call.name)
        except UnknownToolError as exc:
            return self._result(
                call,
                "unknown_tool",
                start,
                error_type=type(exc).__name__,
            )

        try:
            arguments = tool.args_model.model_validate(
                call.arguments
            )
        except ValidationError as exc:
            return self._result(
                call,
                "invalid_arguments",
                start,
                error_type=type(exc).__name__,
            )

        try:
            output = tool.handler(arguments)
        except Exception as exc:
            return self._result(
                call,
                "execution_error",
                start,
                error_type=type(exc).__name__,
            )

        try:
            serialized = json.dumps(
                output,
                ensure_ascii=False,
                default=self._serialize,
            )
        except (TypeError, ValueError) as exc:
            return self._result(
                call,
                "execution_error",
                start,
                error_type=type(exc).__name__,
            )
        
        # 不截断 JSON，以免生成无法解析的工具响应。
        if len(serialized) > self.max_output_chars:
            return self._result(
                call,
                "output_too_large",
                start,
            )

        return self._result(
            call,
            "success",
            start,
            output=json.loads(serialized),
        )

    @staticmethod
    def _serialize(value: Any) -> Any:
        """允许工具返回 Pydantic 对象，但拒绝未知对象类型。"""

        from pydantic import BaseModel

        if isinstance(value, BaseModel):
            return value.model_dump(mode="json")

        raise TypeError(
            f"unsupported tool output type: {type(value).__name__}"
        )

    @staticmethod
    def _result(
        call: ToolCall,
        status: str,
        start: float,
        *,
        output: Any | None = None,
        error_type: str | None = None,
    ) -> ToolExecutionResult:
        """生成统一执行记录。"""

        result = ToolExecutionResult(
            call_id=call.call_id,
            name=call.name,
            status=status,
            output=output,
            elapsed_ms=(perf_counter() - start) * 1000,
            error_type=error_type,
        )

        # 只记录工具执行元数据，不记录参数、结果或异常正文。
        logger.info(
            json.dumps(
                {
                    "event": "agent_tool_call",
                    "request_id": request_id_context.get(),
                    "call_id": result.call_id,
                    "tool_name": result.name,
                    "status": result.status,
                    "duration_ms": round(result.elapsed_ms, 2),
                    "error_type": result.error_type,
                },
                ensure_ascii=False,
            )
        )

        return result
