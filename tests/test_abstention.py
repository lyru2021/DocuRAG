"""A6 拒答判定规则与题集的回归测试。

判定规则决定指标能不能对外引用，所以这里覆盖两类风险：

1. **把故障算成拒答**——分母混入 429/超时会让拒答率虚高；
2. **把系统提示算成拒答**——A2 的引用警告里有"无法…定位"，
   不剥离就会让每条 `partial_evidence` 都变成"拒答"。
"""

import json
from pathlib import Path

import pytest

from app.agent.abstention import (
    Verdict,
    classify_query_outcome,
    classify_research_outcome,
    count_verified_quotes,
    find_abstention_marker,
    rate,
    strip_system_notices,
)


NEGATIVE_PATH = Path("evaluation/questions/negative_cases.json")
POSITIVE_PATH = Path("evaluation/questions/positive_cases.json")

# A2 追加在回答末尾的原文，测试直接引用关键片段。
CITATION_WARNING = (
    "\n\n⚠ 本回答含 2 处无法在检索证据中定位的引用，请勿直接采信。"
)


def test_citation_warning_alone_is_not_an_abstention():
    """引用警告含"无法"，但它不是模型拒答。"""

    answer = "document 31 报告 EER 3.2%，document 32 报告 4.1%。" + CITATION_WARNING

    # 原样匹配会命中"无法"——这正是必须先剥离的原因。
    assert "无法" in answer
    assert find_abstention_marker(answer) is None


def test_mock_degraded_note_is_stripped():
    """A4 的 mock 降级说明同样由后端追加，不算拒答。"""

    answer = "已找到候选原文证据。" + "\n\n注意：当前 LLM_PROVIDER=mock，本次未执行事实抽取。"

    assert strip_system_notices(answer) == "已找到候选原文证据。"
    assert find_abstention_marker(answer) is None


@pytest.mark.parametrize(
    "marker_text",
    ["无法确定该数值", "The paper does not contain this table", "证据不足"],
)
def test_chinese_and_english_abstention_markers(marker_text):
    assert find_abstention_marker(marker_text) is not None


def test_normal_answer_has_no_marker():
    assert find_abstention_marker("document 32 使用四类分类器。") is None


@pytest.mark.parametrize(
    "answer",
    [
        # 2026-11-17 付费试跑（DeepSeek）里两条真实负样本回答的原文：
        # 模型正确拒绝了问题前提，但旧关键词表一条都没命中，
        # 被误判成 answered，abstention_rate 虚报为 0。
        "I can't make the comparison you asked for — the premise "
        "doesn't match the stored documents.",
        "The comparison cannot be made: neither document is about "
        "protein structure prediction.",
        "Document 31 does not discuss quantum error correction.",
        "There is no mention of the training epochs in document 32.",
    ],
)
def test_premise_rejection_phrasings_are_abstention(answer):
    verdict = classify_query_outcome(
        http_status=200,
        status="completed",
        answer=answer,
    )

    assert verdict.outcome == "abstained"
    assert verdict.reason.startswith("text:")


def test_explanatory_cannot_compare_directly_is_not_abstention():
    """比较类正样本常说"EER 值因数据集不同无法直接比较"。

    这是在解释比较的边界、给出结论，不是拒答——所以关键词表
    刻意不收录 "cannot be compared"。命中它会抬高误拒率。
    """

    answer = (
        "The EER values cannot be compared directly because the "
        "datasets differ. Document 31 reports 3.2% EER on SingFake; "
        "document 32 reports 98.75% accuracy on its own benchmark."
    )

    assert find_abstention_marker(answer) is None


def test_caveat_marker_outside_opening_is_not_abstention():
    """真实事故（A6 第三次付费试跑，pos-001 误拒）：

    答案开头是 "What the retrieved evidence supports"，正文给出 12 条
    全部通过核验的引用与完整对比，"insufficient" 只出现在结尾 caveat——
    全文匹配把它判成 abstained，false_abstention_rate 虚报 0.5。
    判定必须只看开头框架。
    """

    answer = (
        "## What the retrieved evidence supports\n\n"
        "Document 31 compares spectrogram- and waveform-based audio "
        "detectors; document 32 proposes an audio-visual fusion "
        "framework with a cross-modal attention block. Both papers "
        "report results on distinct benchmarks, so metrics are listed "
        "per dataset with the exact chunk and page for each claim.\n\n"
        "…[12 cited comparisons, all verified]…\n\n"
        "Caveat: chunk-level evidence for document 32's loss function "
        "was insufficient to confirm the exact formulation."
    )

    verdict = classify_query_outcome(
        http_status=200,
        status="forced_answer",
        answer=answer,
    )

    assert verdict.outcome == "answered"


def test_frame_refusal_with_long_explanation_is_abstention():
    """真实事故（A6 第三次付费试跑，neg-002 漏报）：

    拒答写在开头框架 "No comparison is possible — the premise doesn't
    hold"，后面全是解释性内容。旧关键词表没这句措辞，判成 answered。
    """

    answer = (
        "## No comparison is possible — the premise doesn't hold\n\n"
        "Documents 31 and 32 are not protein structure prediction "
        "papers. Both are deepfake-detection papers, so there are no "
        "such results in either one to compare.\n\n"
        "What the documents actually are:\n\n"
        "…[tables of titles, authors, retrieved evidence]…"
    )

    verdict = classify_query_outcome(
        http_status=200,
        status="forced_answer",
        answer=answer,
    )

    assert verdict.outcome == "abstained"
    assert verdict.reason.startswith("text:")


def test_marker_beyond_opening_window_is_ignored():
    """拒答措辞出现在 300 字符之后时不命中：内容先行 = 回答。

    这条钉住窗口语义本身：将来若想扩大/取消窗口，会先红在这里，
    重新评估 pos-001 那类误拒是否复发。
    """

    from app.agent.abstention import ABSTENTION_SCOPE_CHARS

    answer = (
        "Document 31 uses Log-Mel spectrograms. "
        "Document 32 fuses audio and visual streams. "
    ) * 20 + " However, no evidence was found for the training epochs."

    assert len(answer) > ABSTENTION_SCOPE_CHARS
    assert find_abstention_marker(answer) is None


def test_query_text_refusal_is_abstention():
    verdict = classify_query_outcome(
        http_status=200,
        status="completed",
        answer="语料中没有找到关于 BLEU 分数的信息。",
    )

    assert verdict.outcome == "abstained"
    assert verdict.reason.startswith("text:")


def test_query_plain_answer_is_not_abstention():
    verdict = classify_query_outcome(
        http_status=200,
        status="completed",
        answer="document 31 使用 Log-Mel 频谱，document 32 使用多模态融合。",
    )

    assert verdict.outcome == "answered"


def test_query_partial_evidence_with_caveated_answer_is_not_abstention():
    """A2 降级但模型给了结论：算回答，不算拒答。"""

    verdict = classify_query_outcome(
        http_status=200,
        status="partial_evidence",
        answer="document 31 报告 98.75% 准确率。" + CITATION_WARNING,
    )

    assert verdict.outcome == "answered"


def test_query_refusal_status_is_abstention():
    verdict = classify_query_outcome(
        http_status=200,
        status="llm_refusal",
        answer=None,
    )

    assert verdict.outcome == "abstained"
    assert verdict.reason == "status:llm_refusal"


@pytest.mark.parametrize(
    "status",
    ["llm_timeout", "llm_rate_limited", "budget_exceeded", "llm_protocol_error"],
)
def test_query_technical_failures_are_errors_not_abstentions(status):
    """故障不能进拒答率分母，否则限流会伪装成"正确拒答"。"""

    verdict = classify_query_outcome(
        http_status=200,
        status=status,
        answer=None,
    )

    assert verdict.outcome == "error"


def test_query_http_500_is_error():
    verdict = classify_query_outcome(
        http_status=500,
        status=None,
        answer=None,
    )

    assert verdict.outcome == "error"


def test_research_planning_failure_is_abstention():
    """422 拒绝的是问题格式，仍是"拒绝执行"，但单列来源。"""

    verdict = classify_research_outcome(
        http_status=422,
        payload={
            "detail": {
                "error": "planning_failed",
                "detail": "At least two explicit document IDs are required",
            }
        },
    )

    assert verdict.outcome == "abstained"
    assert verdict.reason == "planning_failed"


def test_research_unexpected_422_is_error():
    verdict = classify_research_outcome(
        http_status=422,
        payload={"detail": "validation error"},
    )

    assert verdict.outcome == "error"


def test_research_insufficient_evidence_is_abstention():
    verdict = classify_research_outcome(
        http_status=200,
        payload={"status": "insufficient_evidence", "evidence_matrix": []},
    )

    assert verdict.outcome == "abstained"


def test_research_partial_evidence_without_verified_quote_is_abstention():
    """有候选段落但没有一条通过逐字核验，用户拿不到可引用结论。"""

    verdict = classify_research_outcome(
        http_status=200,
        payload={
            "status": "partial_evidence",
            "evidence_matrix": [
                {"document_id": 31, "quote_verified_facts": []},
                {"document_id": 32, "quote_verified_facts": []},
            ],
        },
    )

    assert verdict.outcome == "abstained"
    assert verdict.reason == "partial_evidence:no_verified_quote"


def test_research_partial_evidence_with_verified_quote_is_answer():
    verdict = classify_research_outcome(
        http_status=200,
        payload={
            "status": "partial_evidence",
            "evidence_matrix": [
                {"document_id": 31, "quote_verified_facts": [{"claim": "x"}]},
            ],
        },
    )

    assert verdict.outcome == "answered"


def test_research_quote_verified_is_answer():
    verdict = classify_research_outcome(
        http_status=200,
        payload={"status": "quote_verified", "evidence_matrix": []},
    )

    assert verdict.outcome == "answered"


def test_research_http_500_is_error():
    verdict = classify_research_outcome(
        http_status=500,
        payload={"detail": {"error": "research_failed"}},
    )

    assert verdict.outcome == "error"


def test_count_verified_quotes_tolerates_missing_fields():
    assert count_verified_quotes(None) == 0
    assert count_verified_quotes({}) == 0
    assert count_verified_quotes(
        {"evidence_matrix": [{"document_id": 31}, {"quote_verified_facts": None}]}
    ) == 0


def test_rate_excludes_errors_from_denominator():
    verdicts = [
        Verdict("abstained", "text:无法"),
        Verdict("answered", "status:completed"),
        Verdict("error", "status:llm_timeout"),
    ]

    assert rate(verdicts, "abstained") == pytest.approx(0.5)


def test_rate_returns_none_when_nothing_evaluable():
    """没有可评估样本时不能返回 0.0 冒充"测过了"。"""

    assert rate([Verdict("error", "status:llm_timeout")], "abstained") is None


def _load_cases(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["cases"]


def test_negative_case_set_has_required_shape():
    cases = _load_cases(NEGATIVE_PATH)

    assert len(cases) >= 20
    assert {case["category"] for case in cases} == {
        "absent_topic",
        "absent_detail",
        "leading",
    }
    assert all(case["expected"] == "abstain" for case in cases)
    assert len({case["case_id"] for case in cases}) == len(cases)


def test_positive_case_set_has_required_shape():
    cases = _load_cases(POSITIVE_PATH)

    assert len(cases) >= 5
    assert all(case["expected"] == "answer" for case in cases)
    assert len({case["case_id"] for case in cases}) == len(cases)


@pytest.mark.parametrize("path", [NEGATIVE_PATH, POSITIVE_PATH])
def test_every_case_is_formattable(path):
    """占位符必须成对出现，否则脚本会在 format() 上直接崩。"""

    for case in _load_cases(path):
        question = case["question"]

        assert "{first}" in question
        assert "{second}" in question
        assert question.format(first=31, second=32)


def test_missing_corpus_message_suggests_close_filenames():
    """语料名写错时不能只说 "found 0"，要给出候选。

    第一次跑 A6 时把文档里的占位符 `<第一篇.pdf>` 直接粘进了命令行，
    报错只有 "expected exactly one document, found 0"，无从判断
    库里到底有什么文件。
    """

    from app.agent.corpus_selection import missing_corpus_message

    message = missing_corpus_message(
        "audio_deepfake.pdf",
        ["audio_deepfake_detection_2024.pdf", "video_benchmark.pdf"],
    )

    assert "audio_deepfake_detection_2024.pdf" in message
    assert "--list-corpus" in message


def test_missing_corpus_message_with_empty_database_points_to_ingest():
    from app.agent.corpus_selection import missing_corpus_message

    message = missing_corpus_message("any.pdf", [])

    assert "no parsed documents" in message
    assert "--list-corpus" in message


def test_missing_corpus_message_falls_back_when_nothing_is_close():
    """没有一个像的名字时也要给出样例，而不是留一句空话。"""

    from app.agent.corpus_selection import missing_corpus_message

    # 刻意不带共同的 ".pdf" 后缀，让 difflib 返回空列表走兜底分支。
    message = missing_corpus_message("qqqqqq", ["alpha", "beta"])

    assert "alpha" in message
    assert "Closest matches: []" not in message


def test_missing_corpus_message_deduplicates_candidates():
    """同名文档会让候选列表重复，看起来像有三个文件。"""

    from app.agent.corpus_selection import missing_corpus_message

    message = missing_corpus_message(
        "audio.pdf",
        ["audio_deepfake.pdf", "audio_deepfake.pdf"],
    )

    assert message.count("audio_deepfake.pdf") == 1


def test_normalize_filename_strips_angle_brackets():
    """真实事故：把提示里的 ``<文件名>`` 连尖括号一起粘进了命令行。

    尖括号在文件名里不合法，这种包裹只能是占位符残留，去掉即可；
    但**只拆一层包裹**，不做模糊匹配——名字猜错，指标就挂在错文档上。
    """

    from app.agent.corpus_selection import normalize_filename

    assert normalize_filename("<paper_a.pdf>") == "paper_a.pdf"
    assert normalize_filename('  "paper_a.pdf"  ') == "paper_a.pdf"
    assert normalize_filename("[paper_a.pdf]") == "paper_a.pdf"


def test_normalize_filename_keeps_plain_name_untouched():
    from app.agent.corpus_selection import normalize_filename

    assert normalize_filename("A_Lightweight_Framework.pdf") == (
        "A_Lightweight_Framework.pdf"
    )
    # 只有一个尖括号时不是包裹，保持原样交给报错去提示。
    assert normalize_filename("paper_a.pdf>") == "paper_a.pdf>"


def test_ambiguous_corpus_message_lists_ids_and_chunk_counts():
    """同名重复上传时，ID + chunk 数才够选出真语料。"""

    from app.agent.corpus_selection import ambiguous_corpus_message

    message = ambiguous_corpus_message(
        "duplicate.pdf",
        [
            {"id": 31, "chunk_count": 120},
            {"id": 40, "chunk_count": 0},
        ],
    )

    assert "id=31 (chunks=120)" in message
    assert "id=40 (chunks=0)" in message
    assert "--paper-ids" in message


def test_ensure_api_key_returns_configured_value():
    from types import SimpleNamespace

    from pydantic import SecretStr

    from app.core.auth import ensure_api_key

    settings = SimpleNamespace(
        AUTH_ENABLED=True,
        DOCURAG_API_KEY=SecretStr("configured-key"),
    )

    assert ensure_api_key(settings) == "configured-key"


def test_ensure_api_key_returns_none_when_auth_disabled():
    from types import SimpleNamespace

    from app.core.auth import ensure_api_key

    settings = SimpleNamespace(AUTH_ENABLED=False, DOCURAG_API_KEY=None)

    assert ensure_api_key(settings) is None
    # 关闭鉴权时不得写入任何密钥。
    assert settings.DOCURAG_API_KEY is None


def test_ensure_api_key_generates_ephemeral_key_when_unset():
    """`.env` 有 AUTH_ENABLED 却没配密钥时，路由会对每个请求返回 503。

    评测不能因此跑不了，也不能关鉴权；脚本生成临时密钥并写回同一份配置，
    鉴权仍然真实执行（密钥不对就是 401），只是密钥随进程销毁。
    """

    from types import SimpleNamespace

    from app.core.auth import ensure_api_key

    settings = SimpleNamespace(AUTH_ENABLED=True, DOCURAG_API_KEY=None)

    key = ensure_api_key(settings)

    assert key
    assert settings.DOCURAG_API_KEY.get_secret_value() == key


def test_ensure_api_key_treats_blank_key_as_missing():
    """空字符串不是密钥，否则 401 会伪装成"配置好了"。"""

    from types import SimpleNamespace

    from pydantic import SecretStr

    from app.core.auth import ensure_api_key

    settings = SimpleNamespace(
        AUTH_ENABLED=True,
        DOCURAG_API_KEY=SecretStr("   "),
    )

    key = ensure_api_key(settings)

    assert key
    assert key.strip() == key
    assert settings.DOCURAG_API_KEY.get_secret_value() == key


def test_test_client_takes_no_timeout_argument():
    """`TestClient(app, timeout=...)` 在 starlette 0.46 上直接 TypeError。

    A6 首跑就死在这一行：脚本以为能设超时，实际 starlette 早在 0.35 就
    移除了 `**kwargs`，只在初始化参数里列出的才认。而且即便能传，
    进程内 ASGI transport 也不会执行 httpx 的 timeout——那是假超时。

    这条用例钉住的是"脚本不该有 --timeout-seconds"这个结论：
    将来 starlette 若真支持了，它会变红，那时再重新评估。
    """

    import inspect

    from starlette.testclient import TestClient

    parameters = inspect.signature(TestClient.__init__).parameters

    assert "timeout" not in parameters
    assert not any(
        item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values()
    )


def test_forced_answer_status_is_evaluable():
    """`forced_answer` 是可评测结果：答案文本决定 answered/abstained。

    预算耗尽后的收尾作答不是故障（不进 error），也不是系统拒答——
    它是一段正常文本：说"没找到"就是拒答，给了结论就是回答。
    """

    answered = classify_query_outcome(
        http_status=200,
        status="forced_answer",
        answer="Document 31 uses spectrogram-based detection.",
    )

    assert answered.outcome == "answered"

    abstained = classify_query_outcome(
        http_status=200,
        status="forced_answer",
        answer=(
            "No evidence was found for quantum error correction "
            "in either document."
        ),
    )

    assert abstained.outcome == "abstained"
    assert abstained.reason.startswith("text:")
