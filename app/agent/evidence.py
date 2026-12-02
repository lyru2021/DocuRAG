"""从成功的工具结果中选择可追踪的结构化证据。"""
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from app.agent.tool_executor import ToolExecutionResult

class AgentEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    document_id: int = Field(gt=0)
    chunk_id: int = Field(gt=0)
    title: str = Field(min_length=1)
    page_start: int = Field(ge=1)
    page_end: int = Field(ge=1)
    content: str = Field(min_length=1)

def _collect_evidence(results: list[ToolExecutionResult], *, max_evidence: int = 10, ranked: bool = True) -> list[AgentEvidence]:
    """保留先前候选，只以成功的精确读取替换普通搜索候选。"""
    if max_evidence < 1:
        raise ValueError("max_evidence must be positive")
    candidates: dict[tuple[int, int], AgentEvidence] = {}
    exact: set[tuple[int, int]] = set()
    for result in results:
        if result.status != "success" or result.name not in {"search_chunks", "get_evidence"}:
            continue
        rows = result.output if result.name == "search_chunks" else [result.output]
        if not isinstance(rows, list):
            continue
        for candidate in rows:
            if not isinstance(candidate, dict):
                continue
            try:
                item = AgentEvidence.model_validate({key: candidate.get(key) for key in AgentEvidence.model_fields})
            except ValidationError:
                continue
            if item.page_end < item.page_start:
                continue
            key = (item.document_id, item.chunk_id)
            if result.name == "get_evidence":
                # The registered handler validates both IDs against the DB.
                # Its authoritative payload supersedes a prior search payload.
                if key not in exact:
                    candidates[key] = item
                exact.add(key)
            else:
                candidates.setdefault(key, item)
            if not ranked and len(candidates) >= max_evidence:
                return list(candidates.values())
    if len(candidates) <= max_evidence:
        return list(candidates.values())
    # Exact reads are a stronger provenance signal, not a relevance score.
    # Keep input order within each group; ordinary searches never displace one
    # another based only on page, document, or incomparable retrieval scores.
    exact_items = [item for key, item in candidates.items() if key in exact]
    ordinary = [item for key, item in candidates.items() if key not in exact]
    return (exact_items + ordinary)[:max_evidence]


def collect_evidence(results: list[ToolExecutionResult], *, max_evidence: int = 10, ranked: bool = True) -> list[AgentEvidence]:
    """Run the unchanged selector and optionally record its outcome."""
    selected = _collect_evidence(results, max_evidence=max_evidence, ranked=ranked)
    try:
        from app.evaluation.agent_quality.retrieval_trace import current_binding
        binding = current_binding()
        if binding is not None and binding.collector.enabled:
            binding.collector.sink.on_selection(results, selected, max_evidence=max_evidence, ranked=ranked)
    except Exception:
        pass
    return selected
