"""把命令行给出的语料名/ID 解析成真实文档前的纯函数层。

单独成模块只为一个目的：**让这部分逻辑可以在不加载 `.env`、不导入 FastAPI 应用、
不连数据库**的前提下被单测。第一次跑 A6 时三个报错全部出在这里
（占位符没换、尖括号没去、同名文档没提示），而它们都属于"给用户看的一句话"，
不该绑着整个运行时才能验证。
"""

from __future__ import annotations

import difflib
from typing import Any


# 命令行里可能残留的包裹符。真实文件名不会以 `<` 开头 `>` 结尾
# （Windows 不允许这些字符），所以这种包裹只可能是抄模板时带下来的。
PLACEHOLDER_WRAPPERS = ("<>", "[]", "()", '""', "''", "``")


def normalize_filename(raw: str) -> str:
    """去掉一层包裹与首尾空白。

    只拆一层、不改内容：``<paper_a.pdf>`` → ``paper_a.pdf``，
    但拼错的名字原样保留，交给下一步报错。**不做模糊匹配**——
    名字猜错了，整份指标就挂到了错误的文档上。
    """

    cleaned = raw.strip()

    for wrapper in PLACEHOLDER_WRAPPERS:
        opening, closing = wrapper[0], wrapper[1]

        if (
            len(cleaned) > 2
            and cleaned.startswith(opening)
            and cleaned.endswith(closing)
        ):
            return cleaned[1:-1].strip()

    return cleaned


def missing_corpus_message(filename: str, available: list[str]) -> str:
    """文件名对不上时给出候选，避免用户在两篇论文之间互相猜。"""

    unique = list(dict.fromkeys(available))

    if not unique:
        return (
            f"Corpus {filename!r}: the database has no parsed documents. "
            "Ingest and parse the corpus first, then run with --list-corpus "
            "to read the exact filenames."
        )

    suggestions = difflib.get_close_matches(filename, unique, n=5, cutoff=0.3)

    return (
        f"Corpus {filename!r}: no document has exactly this filename. "
        f"Closest matches: {suggestions or unique[:5]}. "
        "Run with --list-corpus to see every parsed document."
    )


def ambiguous_corpus_message(
    filename: str,
    documents: list[dict[str, Any]],
) -> str:
    """同名文档有多条时，把 id 与 chunk 数摆出来让调用方选。

    重复上传会产生同名行，此时文件名不再能标识文档，
    只有 ID 可以；chunk 数则用来判断哪一行才是真正入了库的那份。
    """

    detail = ", ".join(
        f"id={item['id']} (chunks={item['chunk_count']})" for item in documents
    )

    return (
        f"Corpus {filename!r} matches {len(documents)} documents: {detail}. "
        "Pass --paper-ids with the two document IDs instead of --papers."
    )
