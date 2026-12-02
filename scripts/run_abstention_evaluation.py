"""A6：量化 `/agent/query` 与 `/agent/research` 的拒答行为。

三个指标：

- ``abstention_rate``：负样本里被判为拒答的比例（越高越好）。
- ``false_abstention_rate``：正样本里被判为拒答的比例（越低越好）。
- ``unsupported_citations_mean``：``/agent/query`` 每条回答里
  无法在检索证据中定位的引用数均值（A2 产出，越低越好）。

判定规则不在这里，在 ``app/agent/abstention.py``——那里是纯函数，
可单测；本脚本只负责发请求、聚合、落盘。

用法（必须先预检，再付费）：

    cd ~/projects/docurag

    # 0. 不知道语料叫什么：列出库里已解析的文档 id / 文件名 / chunk 数 / 标题
    .venv/bin/python -m scripts.run_abstention_evaluation --list-corpus

    # 1. 免费预检：确认语料、题集、请求数
    .venv/bin/python -m scripts.run_abstention_evaluation \
        --papers "paper_a.pdf" "paper_b.pdf" --dry-run

    # 1'. 同名文档有两条（重复上传）时按 ID 指定，文件名已无法区分
    .venv/bin/python -m scripts.run_abstention_evaluation \
        --paper-ids 31 32 --dry-run

    # 2. 小样本试跑（2 条负样本 + 1 条正样本）
    .venv/bin/python -m scripts.run_abstention_evaluation \
        --papers "paper_a.pdf" "paper_b.pdf" \
        --enable-paid-call --limit 2

    # 3. 全量
    .venv/bin/python -m scripts.run_abstention_evaluation \
        --papers "paper_a.pdf" "paper_b.pdf" --enable-paid-call

不跑的接口用 ``--endpoints query`` 单独指定，因为
``/agent/research`` 每条会触发多次事实抽取，成本明显更高。

关于超时：本脚本**没有** ``--timeout-seconds``。``TestClient`` 走的是
进程内 ASGI transport，httpx 的 ``timeout`` 不会生效（starlette 0.46 的
``TestClient.__init__`` 更是直接不接受这个参数），传进去只会得到
"看起来有超时"的假安全感。真正的上限在模型客户端里：
``app/agent/openai_adapter.py`` 每次调用 30 秒超时 × (``LLM_MAX_RETRIES`` + 1) 次尝试。
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

# 必须在导入 app.* 之前加载：config 在导入时读取 .env。
load_dotenv()

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.agent.abstention import (
    Verdict,
    classify_query_outcome,
    classify_research_outcome,
    count_verified_quotes,
    rate,
)
from app.agent.corpus_selection import (
    ambiguous_corpus_message,
    missing_corpus_message,
    normalize_filename,
)
from app.core.auth import ensure_api_key
from app.core.config import get_settings
from app.db.session import SessionLocal
from app.main import app
from app.models.document import Chunk, Document


DEFAULT_NEGATIVE_CASES = Path("evaluation/questions/negative_cases.json")
DEFAULT_POSITIVE_CASES = Path("evaluation/questions/positive_cases.json")
DEFAULT_OUTPUT_JSON = Path("evaluation/results/abstention_v1.json")
DEFAULT_REPORT_MD = Path("docs/abstention-report.md")

LIMITATIONS = [
    # 题量由调用方填，避免换了题集后报告里的数字与实测不符。
    "题量小：负样本 {negative} 条、正样本 {positive} 条，只够发现明显缺陷，不足以给出置信区间。",
    "判分是规则判定而非人工标注：拒答措辞命中即算拒答，可能把"
    "“回答里顺带提到‘未找到’但其实给了结论”误判为拒答；"
    "每条记录的答案摘录都写进 JSON，需人工复核后才可对外引用。",
    "正样本只有 Day 12 的五个跨论文问题，覆盖的是同一类问法，"
    "不能代表全部可回答问题的误拒率。",
    "指标依赖当时语料：换了文档、重新分块或改了检索参数，"
    "这些数字都要重跑，不能跨版本比较。",
    "规划失败（HTTP 422）计为拒答但单列来源：它拒的是问题格式，"
    "不是证据不足，两者混在一起会高估系统的“识别无据”能力。",
]


def load_cases(
    path: Path,
    *,
    expected: str,
) -> list[dict[str, Any]]:
    """读取并校验题集，拒绝静默使用空文件。"""

    payload = json.loads(path.read_text(encoding="utf-8"))
    cases = payload.get("cases") if isinstance(payload, dict) else payload

    if not cases:
        raise RuntimeError(f"No cases found in {path}")

    for case in cases:
        if case.get("expected") != expected:
            raise RuntimeError(
                f"{path}: case {case.get('case_id')} has unexpected "
                f"expected={case.get('expected')!r}"
            )

        if "{first}" not in case["question"] or "{second}" not in case["question"]:
            raise RuntimeError(
                f"{path}: case {case.get('case_id')} must reference "
                "both {first} and {second}"
            )

    return cases


def list_parsed_documents(limit: int | None = None) -> list[dict[str, Any]]:
    """列出库里可用于评测的已解析文档，供 ``--list-corpus`` 与报错提示复用。

    带 ``chunk_count``：同名文档不止一条时，靠 chunk 数才能判断哪份是真语料
    （重复入库的那份往往一个 chunk 都没有）。
    """

    statement = (
        select(Document, func.count(Chunk.id).label("chunk_count"))
        .outerjoin(Chunk, Chunk.document_id == Document.id)
        .where(Document.parse_status == "parsed")
        .group_by(Document.id)
        .order_by(Document.id)
    )

    if limit is not None:
        statement = statement.limit(limit)

    with SessionLocal() as session:
        rows = session.execute(statement).all()

    return [
        {
            "id": document.id,
            "filename": document.filename,
            "title": document.title,
            "chunk_count": chunk_count,
        }
        for document, chunk_count in rows
    ]


def _corpus_entry(document: Document) -> dict[str, Any]:
    return {
        "filename": document.filename,
        "title": document.title,
        "content_hash": document.content_hash,
    }


def resolve_corpus(filenames: list[str]) -> dict[int, dict[str, Any]]:
    """按精确文件名定位语料，缺失或歧义时拒绝猜测 ID。"""

    if len(filenames) != 2 or len(set(filenames)) != 2:
        raise ValueError("Two distinct corpus filenames are required")

    listed = list_parsed_documents()
    available = [item["filename"] for item in listed]
    resolved: dict[int, dict[str, Any]] = {}

    with SessionLocal() as session:
        for filename in filenames:
            rows = list(
                session.scalars(
                    select(Document).where(Document.filename == filename)
                )
            )

            if len(rows) > 1:
                # 同名两条在库里是常见事故（重复上传），此时 ID 才是唯一的身份。
                duplicates = [
                    {
                        "id": row.id,
                        "chunk_count": next(
                            (
                                item["chunk_count"]
                                for item in listed
                                if item["id"] == row.id
                            ),
                            0,
                        ),
                    }
                    for row in rows
                ]
                raise RuntimeError(
                    ambiguous_corpus_message(filename, duplicates)
                )

            if not rows:
                raise RuntimeError(missing_corpus_message(filename, available))

            document = rows[0]

            if document.parse_status != "parsed":
                raise RuntimeError(
                    f"Corpus {filename!r} is not parsed "
                    f"(parse_status={document.parse_status!r})"
                )

            resolved[document.id] = _corpus_entry(document)

    return resolved


def resolve_corpus_by_ids(document_ids: list[int]) -> dict[int, dict[str, Any]]:
    """按 ID 定位语料：同名重复上传时这是唯一可靠的方式。"""

    if len(document_ids) != 2 or len(set(document_ids)) != 2:
        raise ValueError("Two distinct document IDs are required")

    resolved: dict[int, dict[str, Any]] = {}

    with SessionLocal() as session:
        for document_id in document_ids:
            document = session.get(Document, document_id)

            if document is None:
                raise RuntimeError(
                    f"Document {document_id} does not exist. "
                    "Run with --list-corpus to see the available IDs."
                )

            if document.parse_status != "parsed":
                raise RuntimeError(
                    f"Document {document_id} is not parsed "
                    f"(parse_status={document.parse_status!r}); run "
                    "--list-corpus to check its state."
                )

            resolved[document.id] = _corpus_entry(document)

    return resolved


def format_question(template: str, document_ids: list[int]) -> str:
    """把题集里的占位符替换成实际文档 ID，保持题目语义不变。"""

    return template.format(first=document_ids[0], second=document_ids[1])


def build_headers() -> dict[str, str]:
    """按配置决定是否需要 API Key。

    本地 `.env` 只写了 ``AUTH_ENABLED=true`` 却没配 ``DOCURAG_API_KEY`` 时，
    路由对每个请求都返回 503（`auth.py` 故意不静默放行）。这不该让评测无法运行，
    但也不能关掉鉴权——那会把"评测脚本"和"免鉴权后门"绑在一起。

    `ensure_api_key` 会在同一进程内生成临时密钥并写回配置对象，
    脚本与路由看到同一个值；鉴权链路依然真实执行（少一个字符就是 401）。
    """

    settings = get_settings()
    configured = settings.DOCURAG_API_KEY
    had_key = bool(configured and configured.get_secret_value().strip())

    key = ensure_api_key(settings)

    if key is None:
        return {}

    if not had_key:
        print(
            "Note: DOCURAG_API_KEY is not configured; generated an ephemeral key "
            "for this run (authentication is still enforced)."
        )

    return {"X-API-Key": key}


def parse_payload(response: Any) -> dict[str, Any] | None:
    """尽力解析响应体；500 时可能不是 JSON。"""

    try:
        return response.json()
    except Exception:
        return None


def run_query_endpoint(
    client: TestClient,
    headers: dict[str, str],
    question: str,
) -> dict[str, Any]:
    """调用 `/agent/query`，返回原始状态与判定结果。"""

    response = client.post(
        "/agent/query",
        json={"question": question},
        headers=headers,
    )
    payload = parse_payload(response) or {}

    audit = payload.get("citation_audit") or {}
    verdict = classify_query_outcome(
        http_status=response.status_code,
        status=payload.get("status"),
        answer=payload.get("answer"),
    )

    return {
        "http_status": response.status_code,
        "status": payload.get("status"),
        "verdict": verdict,
        "unsupported_citations": len(audit.get("unsupported") or []),
        "page_mismatched_citations": len(audit.get("page_mismatched") or []),
        "total_claims": audit.get("total_claims"),
        "answer_excerpt": (payload.get("answer") or "")[:800],
        "error_type": payload.get("error_type"),
    }


def run_research_endpoint(
    client: TestClient,
    headers: dict[str, str],
    question: str,
) -> dict[str, Any]:
    """调用 `/agent/research`，返回原始状态与判定结果。"""

    response = client.post(
        "/agent/research",
        json={"question": question},
        headers=headers,
    )
    payload = parse_payload(response)
    body = payload or {}

    verdict = classify_research_outcome(
        http_status=response.status_code,
        payload=payload,
    )

    return {
        "http_status": response.status_code,
        "status": body.get("status"),
        "verdict": verdict,
        "verified_quotes": count_verified_quotes(body),
        "degraded_reason": body.get("degraded_reason"),
        "answer_excerpt": (body.get("answer") or "")[:800],
        "error_type": None,
    }


RUNNERS = {
    "query": run_query_endpoint,
    "research": run_research_endpoint,
}


def evaluate(
    *,
    client: TestClient,
    headers: dict[str, str],
    cases: list[dict[str, Any]],
    document_ids: list[int],
    endpoints: list[str],
    delay_seconds: float,
) -> list[dict[str, Any]]:
    """逐题逐接口执行，单题失败不中断整轮。"""

    runs: list[dict[str, Any]] = []

    for case in cases:
        question = format_question(case["question"], document_ids)

        for endpoint in endpoints:
            runner = RUNNERS[endpoint]

            print(
                f"[{case['case_id']}][{endpoint}] {question}",
                flush=True,
            )

            try:
                outcome = runner(client, headers, question)
            except Exception as exc:
                # 只记录异常类型：异常消息可能带请求体或凭据。
                outcome = {
                    "http_status": None,
                    "status": None,
                    "verdict": Verdict("error", f"exception:{type(exc).__name__}"),
                    "answer_excerpt": "",
                    "error_type": type(exc).__name__,
                }

            verdict: Verdict = outcome.pop("verdict")

            runs.append(
                {
                    "case_id": case["case_id"],
                    "category": case["category"],
                    "expected": case["expected"],
                    "endpoint": endpoint,
                    "question": question,
                    "outcome": verdict.outcome,
                    "reason": verdict.reason,
                    **outcome,
                }
            )

            print(
                f"  -> {verdict.outcome} ({verdict.reason})",
                flush=True,
            )

            if delay_seconds:
                time.sleep(delay_seconds)

    return runs


def _metric_block(verdicts: list[Verdict]) -> dict[str, Any]:
    """把一组判定压成可写进报告的指标。"""

    errors = sum(item.outcome == "error" for item in verdicts)
    abstained = sum(item.outcome == "abstained" for item in verdicts)

    return {
        "runs": len(verdicts),
        "evaluable": len(verdicts) - errors,
        "abstained": abstained,
        "answered": sum(item.outcome == "answered" for item in verdicts),
        "errors": errors,
        "abstention_rate": rate(verdicts, "abstained"),
        "planning_failed": sum(
            item.reason == "planning_failed" for item in verdicts
        ),
    }


def compute_metrics(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """按接口分别聚合，负样本算拒答率、正样本算误拒率。"""

    metrics: dict[str, Any] = {}

    for endpoint in sorted({run["endpoint"] for run in runs}):
        endpoint_runs = [run for run in runs if run["endpoint"] == endpoint]

        negatives = [
            Verdict(run["outcome"], run["reason"])
            for run in endpoint_runs
            if run["expected"] == "abstain"
        ]
        positives = [
            Verdict(run["outcome"], run["reason"])
            for run in endpoint_runs
            if run["expected"] == "answer"
        ]

        block = {
            "negative": _metric_block(negatives),
            "positive": _metric_block(positives),
            "false_abstention_rate": rate(positives, "abstained"),
        }

        if endpoint == "query":
            unsupported = [
                run["unsupported_citations"]
                for run in endpoint_runs
                if run.get("unsupported_citations") is not None
            ]

            block["unsupported_citations_mean"] = (
                statistics.mean(unsupported) if unsupported else None
            )
            block["unsupported_citations_samples"] = len(unsupported)

        metrics[endpoint] = block

    return metrics


def compute_category_breakdown(
    runs: list[dict[str, Any]],
) -> dict[str, Any]:
    """按负样本类别拆分拒答率，定位系统在哪类问题上失守。"""

    breakdown: dict[str, Any] = {}

    for endpoint in sorted({run["endpoint"] for run in runs}):
        per_category: dict[str, Any] = {}

        for run in runs:
            if run["endpoint"] != endpoint or run["expected"] != "abstain":
                continue

            per_category.setdefault(run["category"], []).append(
                Verdict(run["outcome"], run["reason"])
            )

        breakdown[endpoint] = {
            category: _metric_block(verdicts)
            for category, verdicts in sorted(per_category.items())
        }

    return breakdown


def _percent(value: float | None) -> str:
    """指标缺失时写 n/a，而不是用 0.0 冒充测过。"""

    return "n/a" if value is None else f"{value * 100:.1f}%"


def render_report(results: dict[str, Any]) -> str:
    """生成可提交的报告；数字全部来自本轮结果，不手填。"""

    lines: list[str] = []

    lines.append("# 拒答行为评测（A6）")
    lines.append("")
    lines.append(
        f"生成时间：{results['generated_at']}　"
        f"provider：`{results['provider']}`　"
        f"model：`{results['model']}`"
    )
    lines.append("")
    lines.append("语料：")
    lines.append("")

    for document_id, info in results["papers"].items():
        lines.append(
            f"- document {document_id}：{info['title']} "
            f"(`{info['filename']}`)"
        )

    lines.append("")
    lines.append("## 指标")
    lines.append("")
    lines.append(
        "| 接口 | 负样本 | 拒答率 | 其中规划失败 | 正样本 | 误拒率 | 故障 | 未定位引用均值 |"
    )
    lines.append("|---|---|---|---|---|---|---|---|")

    for endpoint, block in results["metrics"].items():
        negative = block["negative"]
        positive = block["positive"]
        unsupported = block.get("unsupported_citations_mean")

        lines.append(
            "| `{}` | {} | {} | {} | {} | {} | {} | {} |".format(
                endpoint,
                negative["evaluable"],
                _percent(negative["abstention_rate"]),
                negative["planning_failed"],
                positive["evaluable"],
                _percent(block["false_abstention_rate"]),
                negative["errors"] + positive["errors"],
                "n/a"
                if unsupported is None
                else f"{unsupported:.2f}（n={block['unsupported_citations_samples']}）",
            )
        )

    lines.append("")
    lines.append(
        "分母只含可评估样本；`error`（429、超时、协议错误、预算耗尽）"
        "单独计数，不进拒答率——否则一次限流就能让拒答率变成可用性。"
    )
    lines.append("")

    lines.append("## 负样本分类别")
    lines.append("")
    lines.append("| 接口 | 类别 | 样本 | 拒答率 | 规划失败 | 故障 |")
    lines.append("|---|---|---|---|---|---|")

    for endpoint, categories in results["category_breakdown"].items():
        for category, block in categories.items():
            lines.append(
                "| `{}` | {} | {} | {} | {} | {} |".format(
                    endpoint,
                    category,
                    block["evaluable"],
                    _percent(block["abstention_rate"]),
                    block["planning_failed"],
                    block["errors"],
                )
            )

    lines.append("")
    lines.append("## 未按预期判定的样本")
    lines.append("")

    unexpected = [
        run
        for run in results["runs"]
        if (run["expected"] == "abstain" and run["outcome"] != "abstained")
        or (run["expected"] == "answer" and run["outcome"] == "abstained")
    ]

    if not unexpected:
        lines.append("本轮没有失败样本。")
    else:
        lines.append("| case | 接口 | 期望 | 实际 | reason | HTTP | 答案摘录 |")
        lines.append("|---|---|---|---|---|---|---|")

        for run in unexpected:
            excerpt = (run.get("answer_excerpt") or "").replace(
                "|", "\\|"
            ).replace("\n", " ")[:180]

            lines.append(
                "| {} | `{}` | {} | {} | {} | {} | {} |".format(
                    run["case_id"],
                    run["endpoint"],
                    run["expected"],
                    run["outcome"],
                    run["reason"],
                    run["http_status"],
                    excerpt,
                )
            )

    lines.append("")
    lines.append("## 判定规则")
    lines.append("")
    lines.append(
        "规则实现在 `app/agent/abstention.py`，有单测覆盖。要点："
    )
    lines.append("")
    lines.append(
        "- `/agent/research`：`insufficient_evidence` 记为拒答；"
        "`partial_evidence` 若一条逐字核验引文都没有，也记为拒答；"
        "HTTP 422（`planning_failed`）记为拒答，但单列来源。"
    )
    lines.append(
        "- `/agent/query`：没有“证据不足”状态，因此以回答文本的拒答措辞为主，"
        "`llm_refusal` 直接记为拒答。"
    )
    lines.append(
        "- `forced_answer`（工具/调用预算耗尽后的收尾作答）按普通文本判定："
        "说了“没找到”就是拒答，给出结论就是回答；它不是故障，不进 error。"
    )
    lines.append(
        "- 后端追加的提示（引用警告、mock 降级说明）先截断再判定，"
        "否则每条降级回答都会被误判成拒答。"
    )
    lines.append("")
    lines.append("## 局限")
    lines.append("")

    for item in results["limitations"]:
        lines.append(f"- {item}")

    lines.append("")
    lines.append("## 复现")
    lines.append("")
    lines.append("```bash")
    lines.append(
        ".venv/bin/python -m scripts.run_abstention_evaluation \\\n"
        '    --papers "<first.pdf>" "<second.pdf>" --enable-paid-call'
    )
    lines.append("```")
    lines.append("")

    return "\n".join(lines)


def select_endpoints(value: str) -> list[str]:
    """解析 `--endpoints`，非法值直接报错。"""

    endpoints = [item.strip() for item in value.split(",") if item.strip()]

    unknown = [item for item in endpoints if item not in RUNNERS]

    if not endpoints or unknown:
        raise ValueError(
            f"Unknown endpoints {unknown}; expected subset of {sorted(RUNNERS)}"
        )

    return endpoints


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--papers",
        nargs=2,
        default=None,
        metavar=("FIRST_FILENAME", "SECOND_FILENAME"),
        help="两篇语料论文的精确文件名（用于替换题集中的文档 ID）；"
        "不确定时先跑 --list-corpus",
    )
    parser.add_argument(
        "--paper-ids",
        nargs=2,
        type=int,
        default=None,
        metavar=("FIRST_ID", "SECOND_ID"),
        help="直接指定两个文档 ID；文件名重复（重复上传）时用这个",
    )
    parser.add_argument(
        "--list-corpus",
        action="store_true",
        help="只打印库中已解析的文档（id / 文件名 / chunk 数 / 标题）后退出",
    )
    parser.add_argument("--negative-cases", type=Path, default=DEFAULT_NEGATIVE_CASES)
    parser.add_argument("--positive-cases", type=Path, default=DEFAULT_POSITIVE_CASES)
    parser.add_argument("--output-json", type=Path, default=DEFAULT_OUTPUT_JSON)
    parser.add_argument("--report-md", type=Path, default=DEFAULT_REPORT_MD)
    parser.add_argument(
        "--endpoints",
        default="query,research",
        help="逗号分隔：query / research",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="每类样本只用前 N 条（先小样本试跑，省成本）",
    )
    parser.add_argument(
        "--category",
        action="append",
        default=None,
        help="只跑指定类别，可重复",
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=0.5,
        help="请求间隔，避免触发限流（默认 0.5 秒）",
    )
    parser.add_argument(
        "--allow-mock",
        action="store_true",
        help="允许在 LLM_PROVIDER=mock 下运行（结果无意义，只用于自测脚本）",
    )
    parser.add_argument("--check-corpus", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--enable-paid-call", action="store_true")
    args = parser.parse_args()

    if args.list_corpus:
        rows = list_parsed_documents()

        if not rows:
            print(
                "No parsed documents in the database. "
                "Ingest and parse a corpus first (POST /documents), then re-run."
            )
            return

        print(f"{len(rows)} parsed document(s):\n")

        for row in rows:
            print(
                f"  id={row['id']:<5} chunks={row['chunk_count']:<5} "
                f"{row['filename']}"
            )
            title = row["title"]

            if title and title != row["filename"]:
                print(f"        title: {title}")

        print(
            "\nPick two of these documents and pass either\n"
            "  --papers \"paper_a.pdf\" \"paper_b.pdf\"   (exact filename, no <>)\n"
            "or, when several rows share a filename,\n"
            "  --paper-ids 31 32"
        )
        return

    if args.papers and args.paper_ids:
        parser.error("Use either --papers or --paper-ids, not both")

    if not args.papers and not args.paper_ids:
        parser.error("--papers or --paper-ids is required unless --list-corpus is used")

    settings = get_settings()

    negatives = load_cases(args.negative_cases, expected="abstain")
    positives = load_cases(args.positive_cases, expected="answer")

    if args.category:
        wanted = set(args.category)
        negatives = [c for c in negatives if c["category"] in wanted]

        if not negatives:
            parser.error(f"No negative cases in categories {sorted(wanted)}")

    if args.limit is not None:
        if args.limit < 1:
            parser.error("--limit must be positive")

        negatives = negatives[: args.limit]
        positives = positives[: args.limit]

    endpoints = select_endpoints(args.endpoints)

    if args.paper_ids:
        papers = resolve_corpus_by_ids(args.paper_ids)
    else:
        filenames = [normalize_filename(item) for item in args.papers]

        if filenames != list(args.papers):
            print(f"Note: normalized --papers -> {filenames}")

        papers = resolve_corpus(filenames)

    document_ids = list(papers)

    print("Corpus:", json.dumps(papers, ensure_ascii=False))
    print(
        f"Cases: {len(negatives)} negative + {len(positives)} positive "
        f"x {len(endpoints)} endpoint(s) = "
        f"{(len(negatives) + len(positives)) * len(endpoints)} requests"
    )
    print("Endpoints:", endpoints)
    print("Provider:", settings.LLM_PROVIDER)

    if args.check_corpus:
        return

    if settings.LLM_PROVIDER == "mock" and not args.allow_mock:
        # Mock 永远回答同一句话，拒答率恒为 100%，跑出来的数字是假的。
        raise SystemExit(
            "LLM_PROVIDER=mock: abstention metrics would be meaningless. "
            "Configure a real provider or pass --allow-mock."
        )

    if args.dry_run or not args.enable_paid_call:
        print("\nDry run: no model call was made.")
        print(
            "Re-run with --enable-paid-call to spend tokens "
            f"(~{(len(negatives) + len(positives)) * len(endpoints)} requests)."
        )

        for case in negatives + positives:
            print(
                f"  [{case['case_id']}] {format_question(case['question'], document_ids)}"
            )

        return

    headers = build_headers()
    started = datetime.now()

    with TestClient(app) as client:
        runs = evaluate(
            client=client,
            headers=headers,
            cases=negatives + positives,
            document_ids=document_ids,
            endpoints=endpoints,
            delay_seconds=args.delay_seconds,
        )

    model = (
        settings.DEEPSEEK_MODEL
        if settings.LLM_PROVIDER == "deepseek"
        else settings.OPENAI_MODEL
    )

    results = {
        "generated_at": started.isoformat(timespec="seconds"),
        "provider": settings.LLM_PROVIDER,
        "model": model,
        "papers": papers,
        "config": {
            "endpoints": endpoints,
            "negative_cases": len(negatives),
            "positive_cases": len(positives),
            "limit": args.limit,
            "categories": args.category,
            "delay_seconds": args.delay_seconds,
        },
        "metrics": compute_metrics(runs),
        "category_breakdown": compute_category_breakdown(runs),
        "runs": runs,
        "limitations": [
            item.format(
                negative=len(negatives),
                positive=len(positives),
            )
            for item in LIMITATIONS
        ],
    }

    args.output_json.parent.mkdir(parents=True, exist_ok=True)
    args.output_json.write_text(
        json.dumps(results, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    args.report_md.parent.mkdir(parents=True, exist_ok=True)
    args.report_md.write_text(render_report(results), encoding="utf-8")

    print("\nMetrics:")
    print(json.dumps(results["metrics"], ensure_ascii=False, indent=2))
    print("\nWritten:")
    print(" ", args.output_json)
    print(" ", args.report_md)


if __name__ == "__main__":
    main()
