"""P0-4 M5：Agent 质量评估统一入口。

三种模式（安全性从参数上就分开了）：

1. **dry-run（默认）**——预检，不调 Provider、不花钱、不产质量指标：

       .venv/bin/python -m scripts.run_agent_quality_evaluation

2. **真实评估（付费）**——必须显式授权 + provider/model + 题数上限 +
   至少一个预算维度（token / LLM 调用数 / 估算费用）：

       .venv/bin/python -m scripts.run_agent_quality_evaluation \
           --enable-paid-call --provider deepseek --model deepseek-chat \
           --max-questions 90 \
           --budget-tokens 2000000 --budget-cost-cny 50.0 \
           --price-input-cny-per-1m 2.0 --price-output-cny-per-1m 6.0

   单题失败不连坐（记 engineering 失败并继续），逐题原子落盘，
   预算超限即停、剩余题记 skipped。

3. **recompute（免费）**——从既有执行快照重算指标 / 诊断 / 审核统计，
   不调 Provider、不重跑 Agent、不覆盖快照：

       .venv/bin/python -m scripts.run_agent_quality_evaluation \
           --recompute-from evaluation/results/agent_quality_<run_id>.json \
           --human-review evaluation/results/agent_quality_<run_id>.human.csv

费用口径：known_usage（逐题记录的已发生用量）与 estimated_cost_cny
（按所配单价估算）分列；估算永远不是账单。

超时说明与 ``run_abstention_evaluation.py`` 相同：``TestClient`` 走进程内
ASGI transport，客户端侧 timeout 是假安全感；真正的上限在模型客户端
（30s × 重试次数）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

# 必须在导入 app.* 之前加载：config 在导入时读取 .env。
load_dotenv()

from app.evaluation.agent_quality.dataset import load_dataset
from app.evaluation.agent_quality.harness import (  # noqa: E402
    EvaluationBudget,
    EvaluationError,
    RunConfig,
    recompute_from_snapshot,
    run_dry_run,
    run_real_evaluation,
)
from app.evaluation.agent_quality.report import write_report

DEFAULT_DATASET = "evaluation/questions/v2/agent_quality_v2.json"
DEFAULT_OUTPUT_DIR = "evaluation/results"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scripts.run_agent_quality_evaluation",
        description="Agent 质量评估：dry-run 预检 / 付费实跑 / 快照重算",
    )

    parser.add_argument("--dataset", default=DEFAULT_DATASET)
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR)

    paid = parser.add_argument_group("真实评估（付费）")
    paid.add_argument(
        "--enable-paid-call",
        action="store_true",
        help="显式授权调用真实 Provider；不加即 dry-run",
    )
    paid.add_argument("--provider", help="Provider 名称（如 deepseek）")
    paid.add_argument("--model", help="模型名（如 deepseek-chat）")
    paid.add_argument(
        "--max-questions",
        type=int,
        default=None,
        help="最大执行题数（付费模式必填；dry-run 默认全部）",
    )
    paid.add_argument("--budget-tokens", type=int, default=None, help="总 token 上限")
    paid.add_argument("--budget-llm-calls", type=int, default=None, help="总 LLM 调用次数上限")
    paid.add_argument("--budget-cost-cny", type=float, default=None, help="估算费用上限（CNY）")
    paid.add_argument(
        "--price-input-cny-per-1m",
        type=float,
        default=None,
        help="输入 token 单价（CNY / 1M），用于费用估算",
    )
    paid.add_argument(
        "--price-output-cny-per-1m",
        type=float,
        default=None,
        help="输出 token 单价（CNY / 1M），用于费用估算",
    )
    paid.add_argument(
        "--delay-seconds",
        type=float,
        default=0.5,
        help="两题之间的间隔（秒），给限流留缓冲",
    )

    recompute = parser.add_argument_group("快照重算（免费）")
    recompute.add_argument(
        "--recompute-from",
        default=None,
        help="既有执行快照 JSON 路径；给出后忽略其余评估参数",
    )
    recompute.add_argument(
        "--human-review",
        default=None,
        help="人审 CSV 路径（须与快照 run id / dataset_sha256 匹配）",
    )

    return parser


def _budget_from(args: argparse.Namespace, max_questions: int) -> EvaluationBudget:
    return EvaluationBudget(
        max_questions=max_questions,
        max_total_tokens=args.budget_tokens,
        max_llm_calls=args.budget_llm_calls,
        max_estimated_cost_cny=args.budget_cost_cny,
        price_input_cny_per_1m=args.price_input_cny_per_1m,
        price_output_cny_per_1m=args.price_output_cny_per_1m,
    )


def cmd_dry_run(args: argparse.Namespace, dataset) -> int:
    max_questions = args.max_questions or len(dataset.cases)
    config = RunConfig(
        dataset_path=args.dataset,
        output_dir=args.output_dir,
        provider=args.provider,
        model=args.model,
        budget=_budget_from(args, max_questions),
        allow_paid_calls=args.enable_paid_call,
        delay_seconds=args.delay_seconds,
    )
    result = run_dry_run(dataset, config)
    print(json.dumps(result, ensure_ascii=False, indent=2))

    if not result["checks_passed"]:
        print("\npre-flight FAILED：请先修复上述 checks 再继续。", file=sys.stderr)
        return 1

    print(
        "\n预检通过。真实评估需要：--enable-paid-call --provider ... --model ... "
        "--max-questions N，且至少设置一个预算上限（--budget-tokens / "
        "--budget-llm-calls / --budget-cost-cny）。",
    )
    return 0


def _resolve_expected_chunk_ids(dataset) -> dict[str, tuple[int, ...]]:
    """运行前把全部锚点解析成 chunk_id——失败即整体中止（数据集漂移检测），
    不允许花了一半的钱才发现锚点对不上。"""

    from app.evaluation.agent_quality.anchors import (
        AnchorResolutionError,
        fetch_document_chunks,
        iter_resolved,
    )
    from app.db.session import SessionLocal

    expected: dict[str, tuple[int, ...]] = {}

    with SessionLocal() as session:
        fetcher = fetch_document_chunks(session)

        for case in dataset.cases:
            resolved = list(iter_resolved(case.expected_evidence, fetcher))
            expected[case.question_id] = tuple(item.chunk_id for item in resolved)

    return expected


def cmd_real(args: argparse.Namespace, dataset) -> int:
    # 付费模式的显式性要求：题数必须给、预算至少一个维度。
    problems: list[str] = []

    if args.max_questions is None:
        problems.append("付费模式必须显式设置 --max-questions")

    if not any(
        (args.budget_tokens, args.budget_llm_calls, args.budget_cost_cny)
    ):
        problems.append(
            "付费模式至少设置一个预算上限："
            "--budget-tokens / --budget-llm-calls / --budget-cost-cny"
        )

    if problems:
        raise EvaluationError(problems)

    config = RunConfig(
        dataset_path=args.dataset,
        output_dir=args.output_dir,
        provider=args.provider,
        model=args.model,
        budget=_budget_from(args, args.max_questions),
        allow_paid_calls=True,
        delay_seconds=args.delay_seconds,
    )

    print("解析证据锚点（数据库精确匹配，失败即中止）…", flush=True)
    expected_chunk_ids = _resolve_expected_chunk_ids(dataset)
    print(f"锚点解析完成：{len(expected_chunk_ids)} 题。", flush=True)

    # 延迟导入：app.main 会拉起整条 FastAPI 栈，dry-run 不需要。
    from fastapi.testclient import TestClient

    from app.core.auth import ensure_api_key
    from app.core.config import get_settings
    from app.evaluation.agent_quality.harness import (
        project_query_payload,
        project_research_payload,
    )
    from app.main import app

    settings = get_settings()
    key = ensure_api_key(settings)
    headers = {"X-API-Key": key} if key else {}
    client = TestClient(app)

    def runner(case, question: str) -> dict:
        path = "/agent/query" if case.endpoint == "query" else "/agent/research"
        started = time.perf_counter()
        response = client.post(path, json={"question": question}, headers=headers)
        latency_ms = (time.perf_counter() - started) * 1000.0

        try:
            payload = response.json()
        except Exception:
            payload = {
                "status": "llm_error",
                "error_type": f"non_json_response:http_{response.status_code}",
            }

        chunk_ids = expected_chunk_ids.get(case.question_id, ())

        if case.endpoint == "query":
            return project_query_payload(
                case,
                payload,
                http_status=response.status_code,
                latency_ms=latency_ms,
                expected_chunk_ids=chunk_ids,
            )

        return project_research_payload(
            case,
            payload,
            http_status=response.status_code,
            latency_ms=latency_ms,
            expected_chunk_ids=chunk_ids,
        )

    run_id = f"aq-{time.strftime('%Y%m%d-%H%M%S')}"
    snapshot_path = Path(args.output_dir) / f"agent_quality_{run_id}.json"

    print(f"开始真实评估（run_id={run_id}，快照 {snapshot_path}）…", flush=True)
    snapshot = run_real_evaluation(
        dataset,
        config,
        runner,
        snapshot_path,
        run_id=run_id,
    )

    print(
        json.dumps(
            {
                "evaluation_run_id": snapshot["evaluation_run_id"],
                "n_executed": snapshot["n_executed"],
                "n_skipped": snapshot["n_skipped"],
                "skip_reason": snapshot["skip_reason"],
                "budget_usage": snapshot["budget_usage"],
                "estimated_cost_cny": (snapshot["cost"] or {}).get("estimated_cost_cny"),
                "snapshot_path": str(snapshot_path),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    print(
        "\n快照已保存。生成报告（免费）：\n"
        f"  .venv/bin/python -m scripts.run_agent_quality_evaluation "
        f"--recompute-from {snapshot_path}"
    )
    return 0


def cmd_recompute(args: argparse.Namespace, dataset) -> int:
    report = recompute_from_snapshot(
        args.recompute_from,
        dataset,
        human_review_path=args.human_review,
    )
    json_path, md_path = write_report(report, args.output_dir)

    review = report["review"]
    print(
        json.dumps(
            {
                "evaluation_run_id": report["meta"]["evaluation_run_id"],
                "source_snapshot": report["source_snapshot_path"],
                "report_json": str(json_path),
                "report_md": str(md_path),
                "review_available": review["available"],
                "n_executed": report["execution"]["n_executed"],
                "provider_invoked": report["meta"]["provider_invoked"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        dataset = load_dataset(args.dataset)

        if args.recompute_from:
            return cmd_recompute(args, dataset)

        if args.enable_paid_call:
            return cmd_real(args, dataset)

        return cmd_dry_run(args, dataset)
    except EvaluationError as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
