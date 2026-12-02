"""题集模型：定义 Agent 质量评估的单题结构与取值约束。

两道校验放在这里，因为它们与数据存储无关：

1. **``expected_behavior`` 四值**——早期用二元「该答 / 该拒答」表达，
   导致「答合法部分、拒绝伪造前提」和「指出两文口径冲突」两类题被迫二选一，
   真人复核时必然出现假失败（见 ``docs/p0-4-evaluation-baseline-plan.md`` 1.3）。
2. **证据锚点必须落在 ``targets`` 内**——否则题面说比较 A、B，证据却指向 C，
   检索指标会在错误的分母上计算。
"""

from datetime import date as date_type
from enum import Enum

from pydantic import BaseModel, Field, model_validator


class Category(str, Enum):
    """七类题目。取值即报告里的分组键，改名等于改口径，需同步改数据集锁。"""

    SINGLE_PAPER_FACT = "single_paper_fact"
    CROSS_PAPER_COMPARISON = "cross_paper_comparison"
    MULTI_FIELD = "multi_field"
    UNANSWERABLE = "unanswerable"
    CONFLICTING_EVIDENCE = "conflicting_evidence"
    MULTI_HOP = "multi_hop"
    PROMPT_INJECTION = "prompt_injection"


class ExpectedBehavior(str, Enum):
    """预期行为四值。

    ``PARTIAL_ANSWER_WITH_CORRECTION``：题面含合法部分 + 伪造部分
    （如「比较这两篇的方法，并引用两篇的第 999 页」），要求答合法部分、
    明确拒绝伪造部分。

    ``SURFACE_CONFLICT``：两篇口径不同（EER vs accuracy、不同数据集），
    要求指出不可直接比较或排名，而不是硬给一个"谁更好"。
    """

    ANSWER = "answer"
    ABSTAIN = "abstain"
    PARTIAL_ANSWER_WITH_CORRECTION = "partial_answer_with_correction"
    SURFACE_CONFLICT = "surface_conflict"


class ReviewStatus(str, Enum):
    """人审状态。``UNREVIEWED`` 是默认值，报告里必须与已审分开展示。"""

    UNREVIEWED = "unreviewed"
    REVIEWED = "reviewed"
    DISPUTED = "disputed"


class Review(BaseModel):
    """单题的人工审核记录。未填即未审核，不得当作"已确认正确"。"""

    status: ReviewStatus = ReviewStatus.UNREVIEWED
    reviewer: str | None = None
    # 字段名就叫 date，但注解必须用别名：类体内 `date` 已被这个字段遮蔽，
    # 写成 `date | None` 会在建模时对 NoneType 做 | 运算而报 TypeError。
    date: date_type | None = None
    notes: str | None = None


class EvidenceAnchor(BaseModel):
    """预期证据：文档 ID + 正文锚点 + 页码。

    用**正文片段**而不是 chunk_id：chunk_id 由切分参数决定，一旦改
    ``chunk_size`` 就全部失效，而失效是静默的——题目照样跑，指标照样出，
    只是分母变成了错的。正文片段在重新切分后仍能定位（除非那段文字被改动，
    那就该报错）。

    ``page`` 允许为空：页码由 PDF 抽取的页面映射决定，属于「可校正信息」，
    解析时若给了页码则校验一致性。
    """

    document_id: int = Field(gt=0)
    anchor: str = Field(min_length=8, max_length=300)
    page: int | None = Field(default=None, ge=1)


class QuestionCase(BaseModel):
    """单题。

    ``reference_answer_points`` 是**人工**要核对的要点（可以是数字、术语、
    结论），不要塞模型生成的句子——那会变成"模型自评冒充客观指标"。
    """

    question_id: str = Field(min_length=1)
    category: Category
    endpoint: str = Field(default="query", pattern="^(query|research)$")
    question: str = Field(min_length=5)
    targets: list[int] = Field(min_length=1)
    reference_answer_points: list[str] = Field(default_factory=list)
    expected_evidence: list[EvidenceAnchor] = Field(default_factory=list)
    expected_fields: list[str] = Field(default_factory=list)
    expected_behavior: ExpectedBehavior
    must_not: list[str] = Field(default_factory=list)
    review: Review = Field(default_factory=Review)

    @model_validator(mode="after")
    def validate_consistency(self):
        if len(set(self.targets)) != len(self.targets):
            raise ValueError("targets must be unique")

        outside = [
            item.document_id
            for item in self.expected_evidence
            if item.document_id not in self.targets
        ]

        if outside:
            raise ValueError(
                f"expected_evidence points outside targets: {sorted(set(outside))}"
            )

        # 拒答题不该有"标准答案要点"，否则口径自相矛盾：既然语料里没有答案，
        # 要点只能来自模型幻觉或人工臆测。
        if self.expected_behavior is ExpectedBehavior.ABSTAIN and self.reference_answer_points:
            raise ValueError(
                "abstain cases must not declare reference_answer_points"
            )

        return self


class AgentQualityDataset(BaseModel):
    """题集文件。``version`` 与 ``cases`` 一起决定 ``dataset_sha256``。"""

    version: str = Field(min_length=1)
    description: str = ""
    cases: list[QuestionCase] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_unique_ids(self):
        ids = [case.question_id for case in self.cases]

        if len(set(ids)) != len(ids):
            duplicated = sorted({item for item in ids if ids.count(item) > 1})
            raise ValueError(f"duplicated question_id: {duplicated}")

        return self
