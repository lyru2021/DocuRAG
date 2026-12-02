"""B-2：可关闭的 FTS OR 查询构造（纯 stdlib，不连数据库、不 import ORM）。

只解决一件事：把「多词 AND」的 tsquery 布尔关系换成「OR」，**第一轮不引入**
覆盖度排序、停用词策略或加权规则。

设计要点（对应 B-2 任务书「查询构造要求」）：

1. **特殊字符与 tsquery 操作符**：用严格词法切分，只保留 ASCII
   ``[a-z0-9]+`` 或 CJK ``[\\u4e00-\\u9fff]+`` 串；``| & ! ( ) : * <-> ' "``
   等全部作为分隔符丢弃，绝不可能进入生成的 tsquery。
2. **去空项**：切分结果逐项校验，空项不进入 terms。
3. **确定性去重**：保序去重（``dict.fromkeys``），同一输入恒定输出。
4. **可审计**：``FtsOrQuery`` 保留 ``raw_query`` / ``terms`` /
   ``expression`` / ``rule_version``，且 ``expression`` 可由 ``terms``
   唯一复现（``" | ".join(f"'{t}'" for t in terms)``）。
5. **参数绑定**：``expression`` 作为 ``to_tsquery('simple', :expr)`` 的
   绑定参数值返回，由 Repository 用 SQLAlchemy ``func`` 构造；本模块从不
   拼接 SQL 字符串。
6. **安全退化**：空查询 / 全无效字符 → ``valid=False`` + 明确 ``reason``，
   Repository 退回原 ``websearch_to_tsquery``（AND），**不放宽成无条件全表**。
7. **不放大**：无有效词项时退化到 AND（``@@`` 条件始终存在），不产生
   空 tsquery / 匹配一切 / 前缀通配 ``:*``。
8. **索引**：本模块只产出 tsquery 文本；Repository 侧 ``@@`` 左侧
   ``to_tsvector('simple', content)`` 表达式逐字不变，GIN 表达式索引
   ``ix_chunks_content_fts`` 仍为可用候选。

每个词项用单引号包裹为 tsquery lexeme（``'graph'``）；由于词项已被限制为
纯字母数字或纯 CJK，单引号注入在构造阶段即不可能发生。

``simple`` 配置对中文不做分词，OR 化主要面向英文术语；中英文混合只保证
语法安全 / 有界 / 不报错，不承诺中文命中效果（真实行为由 DB 测试观察）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

RULE_VERSION = "b2-or-v1"
MAX_QUERY_CHARS = 512      # 超长输入先截断到有界长度再切分
MAX_TERM_CHARS = 64        # 单个词项最大长度
MAX_TERMS = 16             # 参与 OR 的最大词项数

# 只认两类 token：ASCII 字母数字串 / 连续 CJK 串。其余一切字符都是分隔符。
_TOKEN = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+")
_TOKEN_FULL = re.compile(r"^[a-z0-9]+$|^[\u4e00-\u9fff]+$")


@dataclass(frozen=True)
class FtsOrQuery:
    """一次 OR 查询构造的全部可审计信息。"""

    raw_query: str
    terms: tuple[str, ...]
    expression: str
    valid: bool
    reason: str            # "ok" | "empty" | "no_valid_terms"
    rule_version: str
    truncated: bool

    @property
    def tsquery_argument(self) -> str | None:
        """给 ``to_tsquery('simple', :expr)`` 的绑定参数；无效时 None。"""
        return self.expression if self.valid else None


def _invalid(raw_query: str, reason: str, truncated: bool) -> FtsOrQuery:
    return FtsOrQuery(
        raw_query=raw_query,
        terms=(),
        expression="",
        valid=False,
        reason=reason,
        rule_version=RULE_VERSION,
        truncated=truncated,
    )


def build_or_tsquery(query: str) -> FtsOrQuery:
    """把用户查询构造成 ``'t1' | 't2' | ...`` 形式的 OR tsquery 文本。

    纯函数、确定性、无副作用。空 / 无效查询返回 ``valid=False``，调用方
    必须退化到原 AND 逻辑（见 ``ChunkSearchRepository``）。
    """
    raw_query = query if isinstance(query, str) else ""
    stripped = raw_query.strip()

    if not stripped:
        return _invalid(raw_query, "empty", False)

    truncated = len(stripped) > MAX_QUERY_CHARS
    scoped = stripped[:MAX_QUERY_CHARS].lower()

    raw_tokens = _TOKEN.findall(scoped)
    # 逐项截断 + 去空项 + 校验词项仍是安全 token。
    normalized: list[str] = []
    for token in raw_tokens:
        if not token:
            continue
        term = token[:MAX_TERM_CHARS]
        if len(token) > MAX_TERM_CHARS:
            truncated = True
        if not term or not _TOKEN_FULL.match(term):
            continue
        normalized.append(term)

    # 确定性去重（保序）。
    ordered = list(dict.fromkeys(normalized))
    if len(ordered) > MAX_TERMS:
        truncated = True
    terms = tuple(ordered[:MAX_TERMS])

    if not terms:
        return _invalid(raw_query, "no_valid_terms", truncated)

    expression = " | ".join(f"'{term}'" for term in terms)
    return FtsOrQuery(
        raw_query=raw_query,
        terms=terms,
        expression=expression,
        valid=True,
        reason="ok",
        rule_version=RULE_VERSION,
        truncated=truncated,
    )
