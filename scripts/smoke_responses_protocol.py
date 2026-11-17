"""显式启用后，用真实模型验证本地只读工具的 Responses 协议闭环。"""

import argparse
import json
import os


def main(argv: list[str] | None = None) -> int:
    """默认只显示提示；付费调用必须通过命令行开关启用。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enable-paid-call", action="store_true")
    parser.add_argument("--provider", choices=["openai", "deepseek"], default="openai")
    parser.add_argument("--model", default=None)
    args = parser.parse_args(argv)

    if not args.enable_paid_call:
        print("No model called. Use --enable-paid-call to explicitly enable API usage.")
        return 0

    from dotenv import load_dotenv

    from app.agent.openai_adapter import OpenAIAdapter
    from app.agent.research_agent import ResearchAgent
    from app.agent.tool_executor import ToolExecutor
    from app.agent.tool_registry import RegisteredTool, ToolRegistry
    from app.agent.tool_schemas import StrictToolArgs

    load_dotenv()
    key_name = "OPENAI_API_KEY" if args.provider == "openai" else "DEEPSEEK_API_KEY"
    api_key = os.getenv(key_name, "").strip()
    if not api_key:
        print(f"{key_name} is required; no model called.")
        return 1

    class ProbeArgs(StrictToolArgs):
        """仅允许一个固定用途的探针参数。"""

        marker: str

    registry = ToolRegistry()
    registry.register(RegisteredTool(
        name="protocol_probe",
        description="Return the probe marker. Call once to verify the protocol.",
        args_model=ProbeArgs,
        handler=lambda values: {"marker": values.marker},
    ))
    model = args.model or os.getenv(
        "OPENAI_MODEL" if args.provider == "openai" else "DEEPSEEK_MODEL",
        "gpt-5-mini" if args.provider == "openai" else "deepseek-flash",
    )
    adapter = OpenAIAdapter(
        model=model, provider=args.provider, api_key=api_key, timeout=30.0,
        base_url="https://api.deepseek.com" if args.provider == "deepseek" else None,
    )
    try:
        result = ResearchAgent(
            adapter, ToolExecutor(registry, max_calls=2, max_output_chars=1000),
            max_llm_calls=3,
        ).run(
            "Protocol smoke test: call protocol_probe with marker PROTOCOL_OK. "
            "After receiving its successful result, reply only PROTOCOL_OK."
        )
    finally:
        adapter.client.close()

    passed = (
        result.status == "completed"
        and result.llm_calls >= 2
        and result.answer is not None
        and result.answer.strip() == "PROTOCOL_OK"
        and any(item.status == "success" for item in result.tool_results)
    )
    # 不输出原生历史、reasoning、原始异常或模型文本。
    print(json.dumps({
        "passed": passed, "provider": args.provider, "model": model,
        "status": result.status, "llm_calls": result.llm_calls,
        "tool_calls": result.tool_calls, "total_tokens": result.total_tokens,
        "error_type": result.error_type,
    }))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
