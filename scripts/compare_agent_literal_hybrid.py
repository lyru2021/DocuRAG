"""对比 Agent 工具链下 literal 与 hybrid 的召回差异（A3 验收用）。

对同一个问题、同一个检索词，只切换 `search_chunks` 的 mode，
用 `collect_evidence()` 统计真实可用证据数量，输出可直接贴进报告的表格。

用法（必须在项目根目录、激活 `.venv` 后执行）：

    python -m scripts.compare_agent_literal_hybrid \
        --question "Compare the detection methods used in document 31 and document 32."
"""

import argparse
import sys

from dotenv import load_dotenv

# 必须在导入数据库 Session 前加载环境变量。
load_dotenv()

from app.agent.evidence import collect_evidence  # noqa: E402
from app.agent.paper_tools import build_paper_tool_registry  # noqa: E402
from app.agent.research_planner import (  # noqa: E402
    ResearchPlanningError,
    build_retrieval_plan,
)
from app.agent.tool_db import make_production_tool_session  # noqa: E402
from app.agent.tool_executor import ToolExecutor  # noqa: E402
from app.agent.tool_schemas import ToolCall  # noqa: E402


QUESTIONS = [
    "Compare the detection methods used in document {first} and document {second}.",
    "Compare the datasets and experimental conditions in document {first} and document {second}.",
    "Compare the evaluation metrics reported in document {first} and document {second}.",
    "Compare the main experimental findings in document {first} and document {second}.",
    "Compare the similarities and differences in deepfake detection between document {first} and document {second}.",
]


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument(
        "--question",
        default=None,
        help="中文/英文研究问题；省略时依次跑内置的 5 类跨论文问题",
    )
    parser.add_argument(
        "--first",
        type=int,
        default=31,
        help="内置问题使用的第一个文档 ID",
    )
    parser.add_argument(
        "--second",
        type=int,
        default=32,
        help="内置问题使用的第二个文档 ID",
    )
    parser.add_argument(
        "--mode",
        choices=["plan", "all"],
        default="plan",
        help="plan=只跑 planner 给出的检索词；all=跑 5 类内置问题",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=3000,
        help="单条 SQL 的 statement_timeout（毫秒）",
    )

    return parser.parse_args()


def run_search(executor, mode, arguments, call_id):
    """用同一组参数、不同 mode 执行一次工具调用。"""

    return executor.execute(
        ToolCall(
            call_id=call_id,
            name="search_chunks",
            arguments={**arguments, "mode": mode},
        )
    )


def count_evidence(result):
    """返回可追踪证据数量与 (document_id, chunk_id) 集合。"""

    evidence = collect_evidence([result])

    return (
        len(evidence),
        {(item.document_id, item.chunk_id) for item in evidence},
    )


def compare_one(executor, task, index):
    """对单个检索任务做 literal / hybrid 对比。"""

    arguments = dict(task["arguments"])

    literal = run_search(
        executor,
        "literal",
        arguments,
        f"a3-literal-{index}",
    )
    hybrid = run_search(
        executor,
        "hybrid",
        arguments,
        f"a3-hybrid-{index}",
    )

    literal_count, literal_keys = count_evidence(literal)
    hybrid_count, hybrid_keys = count_evidence(hybrid)

    return {
        "document_id": arguments["document_id"],
        "query": arguments["query"],
        "literal_status": literal.status,
        "hybrid_status": hybrid.status,
        "literal_evidence": literal_count,
        "hybrid_evidence": hybrid_count,
        "gained": sorted(
            key[1] for key in hybrid_keys - literal_keys
        ),
        "lost": sorted(
            key[1] for key in literal_keys - hybrid_keys
        ),
    }


def render(rows):
    """输出可直接粘贴进 Markdown 报告的表格。"""

    lines = [
        "| 文档 | 检索词 | literal 证据 | hybrid 证据 | 净增 | hybrid 新增 chunk | literal 独有 chunk |",
        "|---|---|---|---|---|---|---|",
    ]

    for row in rows:
        delta = row["hybrid_evidence"] - row["literal_evidence"]

        lines.append(
            "| {doc} | {query} | {lit} | {hyb} | {delta:+d} | {gained} | {lost} |".format(
                doc=row["document_id"],
                query=row["query"],
                lit=row["literal_evidence"],
                hyb=row["hybrid_evidence"],
                delta=delta,
                gained=", ".join(str(item) for item in row["gained"]) or "-",
                lost=", ".join(str(item) for item in row["lost"]) or "-",
            )
        )

    total_literal = sum(row["literal_evidence"] for row in rows)
    total_hybrid = sum(row["hybrid_evidence"] for row in rows)

    lines.append("")
    lines.append(
        f"合计：literal {total_literal} 条，hybrid {total_hybrid} 条，"
        f"净增 {total_hybrid - total_literal:+d} 条。"
    )

    degraded = [
        row
        for row in rows
        if row["literal_status"] != "success"
        or row["hybrid_status"] != "success"
    ]

    if degraded:
        lines.append("")
        lines.append("以下任务存在工具失败，数字不可直接采信：")

        for row in degraded:
            lines.append(
                f"- document {row['document_id']} / {row['query']}: "
                f"literal={row['literal_status']}, "
                f"hybrid={row['hybrid_status']}"
            )

    return "\n".join(lines)


def main():
    args = parse_args()

    if args.question:
        questions = [args.question]
    elif args.mode == "all":
        questions = [
            question.format(first=args.first, second=args.second)
            for question in QUESTIONS
        ]
    else:
        questions = [QUESTIONS[0].format(first=args.first, second=args.second)]

    executor = ToolExecutor(
        build_paper_tool_registry(
            make_production_tool_session(args.timeout)
        ),
        max_calls=20,
    )

    rows = []
    index = 0

    for question in questions:
        try:
            plan = build_retrieval_plan(question)
        except ResearchPlanningError as exc:
            print(f"跳过（规划失败）：{question}\n  原因：{exc}")
            continue

        print(f"\n问题：{question}")

        for task in plan:
            index += 1
            rows.append(compare_one(executor, task, index))

    if not rows:
        print("没有可对比的任务，请检查问题是否包含两个文档 ID 与已知研究维度。")
        return 2

    print()
    print(render(rows))
    print()
    print("把上面的表格贴进 docs/day-a3-report.md 的「实测」一节。")

    return 0


if __name__ == "__main__":
    sys.exit(main())
