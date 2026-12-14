"""智能问答检索：按意图类型路由知识源，跨知识库 hybrid + RRF + rerank。

与候选补全的 `retriever.py` 完全独立：不复用候选检索的过滤条件与状态字段。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from qdrant_client.models import (
    FieldCondition,
    Filter,
    IsEmptyCondition,
    MatchValue,
    PayloadField,
    ScoredPoint,
)
from sqlalchemy.orm import Session

from app.models import (
    ChatQuestionMode,
    KnowledgeBase,
    KnowledgeBaseIndexingMode,
    KnowledgeBaseRetrievalMode,
    KnowledgeBaseType,
)
from app.rag.embedding import encode_dense, sparse_encode
from app.rag.qa_rewrite import rewrite_retrieval_query
from app.rag.qdrant_store import QdrantStore
from app.rag.reranker import RerankError, rerank_documents
from app.rag.schema import QA_EVIDENCE_MAX_CHARS
from app.repositories.knowledge_base_repository import KnowledgeBaseRepository
from app.services.knowledge_base_service import resolve_kb_type

_RECALL_LIMIT = 30
_RERANK_DOCUMENT_MAX_CHARS = 2000
_RRF_K = 60
_DEFAULT_SEMANTIC_WEIGHT = 50
# 片段长度达到该值才按文本去重，避免把极短的通用行误合并
_EVIDENCE_TEXT_KEY_MIN = 20
# CRAG 式自评估：证据为空或 top_score 低于该值时触发一轮查询改写重查
_REWRITE_TRIGGER_SCORE = 0.4
# 这些状态下分数不可比或无检索意义，不做改写重查
_REWRITE_SKIP_STATUSES = {"skipped", "rerank_degraded"}

# 各意图类型对应的知识库类型：库级严格一一对应，决定扫描哪些库
MODE_KB_TYPES: dict[str, set[str]] = {
    ChatQuestionMode.command.value: {
        KnowledgeBaseType.manual.value,
    },
    ChatQuestionMode.troubleshoot.value: {
        KnowledgeBaseType.troubleshooting.value,
    },
    ChatQuestionMode.knowledge.value: {
        KnowledgeBaseType.architecture.value,
    },
}

# 各类型的检索串模板：补上领域词，提升 sparse 命中率
MODE_QUERY_SUFFIX: dict[str, str] = {
    ChatQuestionMode.command.value: "配置命令 参数 视图",
    ChatQuestionMode.troubleshoot.value: "故障 排查 处理",
    ChatQuestionMode.knowledge.value: "",
}


@dataclass
class QaEvidence:
    """一条问答证据。"""

    kb_id: int
    doc_id: int
    file_name: str
    chunk_index: int
    point_id: str
    score: float
    text: str


@dataclass
class QaRetrievalResult:
    """检索结果与置信度。"""

    evidences: list[QaEvidence] = field(default_factory=list)
    top_score: float = 0.0
    trace: dict[str, Any] = field(default_factory=dict)


@dataclass
class _Recall:
    point: ScoredPoint
    kb_id: int
    text: str
    score: float = 0.0


def _build_query(query: str, mode: str) -> str:
    suffix = MODE_QUERY_SUFFIX.get(mode, "")
    return f"{query}\n{suffix}".strip()


def _dense_enabled(base: KnowledgeBase) -> bool:
    return (
        base.retrieval_mode
        in {KnowledgeBaseRetrievalMode.embedding, KnowledgeBaseRetrievalMode.hybrid}
        and base.indexing_mode == KnowledgeBaseIndexingMode.high
    )


def _sparse_enabled(base: KnowledgeBase) -> bool:
    return (
        base.retrieval_mode
        in {KnowledgeBaseRetrievalMode.bm25, KnowledgeBaseRetrievalMode.hybrid}
        or not _dense_enabled(base)
    )


def _merge_rrf(
    dense_recalls: list[_Recall],
    sparse_recalls: list[_Recall],
    semantic_weight: int,
) -> list[_Recall]:
    """加权 RRF 融合 dense / sparse 两路召回结果。"""
    merged: dict[str, _Recall] = {}
    both = bool(dense_recalls and sparse_recalls)
    dense_weight = semantic_weight / 100 if both else 1.0
    sparse_weight = 1 - dense_weight if both else 1.0

    def add(items: list[_Recall], weight: float) -> None:
        for rank, item in enumerate(items, start=1):
            point_id = str(item.point.id)
            if point_id not in merged:
                merged[point_id] = _Recall(
                    point=item.point, kb_id=item.kb_id, text=item.text
                )
            merged[point_id].score += weight / (_RRF_K + rank)

    add(dense_recalls, dense_weight)
    add(sparse_recalls, sparse_weight)

    deduplicated: dict[tuple[int, int], _Recall] = {}
    for recall in merged.values():
        payload = recall.point.payload or {}
        doc_id = int(payload.get("doc_id") or 0)
        group_index = int(payload.get("parent_index", payload.get("chunk_index") or 0))
        key = (doc_id, group_index)
        current = deduplicated.get(key)
        if current is None or recall.score > current.score:
            deduplicated[key] = recall
    return sorted(deduplicated.values(), key=lambda item: item.score, reverse=True)


def _retrieve_once(
    db: Session,
    *,
    query: str,
    mode: str,
    vendor: str | None = None,
    trace_id: str | None = None,
    current_only: bool = False,
) -> QaRetrievalResult:
    """单轮检索：按意图类型路由知识库，跨库 hybrid + RRF + rerank。

    `current_only=True` 时只召回 metadata.status=current 的文档版本。
    """
    allowed_types = MODE_KB_TYPES.get(
        mode, MODE_KB_TYPES[ChatQuestionMode.knowledge.value]
    )
    retrieval_query = _build_query(query, mode)
    trace: dict[str, Any] = {"status": "skipped", "query": retrieval_query, "mode": mode}
    stored = KnowledgeBaseRepository(db).list_all()
    if not stored:
        trace["reason"] = "no_knowledge_base"
        return QaRetrievalResult(trace=trace)

    # 库级路由：只有类型匹配当前意图的知识库才会被检索
    targets = [
        base
        for base in stored
        if resolve_kb_type(base).value in allowed_types
    ]
    if not targets:
        trace.update(status="skipped", reason="no_knowledge_base_for_mode", kb_ids=[])
        return QaRetrievalResult(trace=trace)

    dense_vector: list[float] | None = None
    dense_attempted = any(_dense_enabled(base) for base in targets)
    if dense_attempted:
        try:
            dense_vector = encode_dense(
                [retrieval_query], biz_type="chat_messages", trace_id=trace_id
            )[0][0]
        except Exception as exc:  # noqa: BLE001  向量服务不可用时降级到 sparse
            trace["dense_error"] = str(exc)[:300]

    recalls: list[_Recall] = []
    dense_recalls: list[_Recall] = []
    sparse_recalls: list[_Recall] = []
    visited: list[int] = []
    for base in targets:
        must = [FieldCondition(key="kb_id", match=MatchValue(value=base.id))]
        if current_only:
            must.append(
                FieldCondition(
                    key="metadata.status", match=MatchValue(value="current")
                )
            )
        # 厂商过滤前移到 Qdrant Filter：本厂商或未标注厂商的 chunk 都可召回，
        # 避免特定厂商内容被其他厂商文档挤出召回窗口
        should = None
        if vendor and vendor != "all":
            should = [
                FieldCondition(key="metadata.vendor", match=MatchValue(value=vendor)),
                IsEmptyCondition(is_empty=PayloadField(key="metadata.vendor")),
            ]
        filter_ = Filter(must=must, should=should)
        try:
            with QdrantStore(base.vector_store_name) as store:
                if dense_vector is not None and _dense_enabled(base):
                    points = store.search_dense(
                        vector=dense_vector, query_filter=filter_, limit=_RECALL_LIMIT
                    )
                    dense_recalls.extend(
                        _Recall(
                            point=point,
                            kb_id=base.id,
                            text=str((point.payload or {}).get("text") or ""),
                        )
                        for point in points
                    )
                if _sparse_enabled(base):
                    points = store.search_sparse(
                        vector=sparse_encode(retrieval_query),
                        query_filter=filter_,
                        limit=_RECALL_LIMIT,
                    )
                    sparse_recalls.extend(
                        _Recall(
                            point=point,
                            kb_id=base.id,
                            text=str((point.payload or {}).get("text") or ""),
                        )
                        for point in points
                    )
            visited.append(base.id)
        except Exception as exc:  # noqa: BLE001  单个知识库异常不影响其他库
            trace.setdefault("errors", {})[str(base.id)] = str(exc)[:300]

    recalls = dense_recalls + sparse_recalls
    trace["kb_ids"] = visited
    trace["recall_count"] = len(recalls)
    if not recalls:
        trace.update(status="no_recall", reason="no_matching_chunks")
        return QaRetrievalResult(trace=trace)

    # 语义权重按库配置生效：各库先独立融合，再合并排序
    weights = {
        base.id: max(
            0,
            min(100, int(base.hybrid_semantic_weight or _DEFAULT_SEMANTIC_WEIGHT)),
        )
        for base in targets
    }
    fused: list[_Recall] = []
    for base in targets:
        kb_dense = [item for item in dense_recalls if item.kb_id == base.id]
        kb_sparse = [item for item in sparse_recalls if item.kb_id == base.id]
        if kb_dense or kb_sparse:
            fused.extend(_merge_rrf(kb_dense, kb_sparse, weights[base.id]))
    fused.sort(key=lambda item: item.score, reverse=True)
    trace["semantic_weights"] = {str(kb_id): weight for kb_id, weight in weights.items()}
    # 厂商过滤已在 Qdrant Filter 完成，这里不再后置过滤
    trace["fused_count"] = len(fused)
    if not fused:
        trace.update(status="no_recall", reason="no_matching_chunks")
        return QaRetrievalResult(trace=trace)

    # 检索条数与阈值一律以知识库配置为准
    top_k = max(1, min(max(int(base.hybrid_top_k) for base in targets), len(fused)))
    thresholds = {base.id: float(base.hybrid_score_threshold) for base in targets}
    try:
        scores = rerank_documents(
            query=retrieval_query,
            documents=[item.text[:_RERANK_DOCUMENT_MAX_CHARS] for item in fused],
            top_n=top_k,
            biz_type="chat_messages",
            trace_id=trace_id,
        )
        selected = [
            item
            for item in scores
            if item.score >= thresholds[fused[item.index].kb_id]
        ][:top_k]
        trace.update(
            status="reranked",
            thresholds={str(kb_id): value for kb_id, value in thresholds.items()},
            rerank_top=scores[0].score if scores else 0.0,
        )
        evidences = dedupe_evidences(
            [_evidence(fused[item.index], item.score) for item in selected]
        )
        top_score = float(scores[0].score) if scores else 0.0
        if not evidences:
            trace.update(status="below_threshold")
        return QaRetrievalResult(evidences=evidences, top_score=top_score, trace=trace)
    except RerankError as exc:
        # Rerank 未配置或失败：退化为加权 RRF 排序，分数不可与阈值直接比较
        trace.update(status="rerank_degraded", rerank_error=str(exc)[:300])
        evidences = dedupe_evidences(
            [_evidence(item, item.score) for item in fused[:top_k]]
        )
        return QaRetrievalResult(
            evidences=evidences,
            top_score=evidences[0].score if evidences else 0.0,
            trace=trace,
        )


def retrieve_for_qa(
    db: Session,
    *,
    query: str,
    mode: str,
    vendor: str | None = None,
    trace_id: str | None = None,
    current_only: bool = False,
    allow_rewrite: bool = True,
) -> QaRetrievalResult:
    """带 CRAG 式自评估的检索入口。

    首轮结果证据为空或 top_score 低于改写触发线时，用 LLM 把查询改写为
    术语化表达再重查一轮，取两次中 top_score 更高者。仅重查 1 轮且不嵌套，
    改写失败或无差异时静默用首轮结果。调用方查询已是术语化表达
    （审核候选生成、工具补查）时传 `allow_rewrite=False` 直通。
    """
    first = _retrieve_once(
        db,
        query=query,
        mode=mode,
        vendor=vendor,
        trace_id=trace_id,
        current_only=current_only,
    )
    trace = first.trace
    if not allow_rewrite or trace.get("status") in _REWRITE_SKIP_STATUSES:
        trace.setdefault("rewrite_applied", False)
        return first
    if first.evidences and first.top_score >= _REWRITE_TRIGGER_SCORE:
        trace["rewrite_applied"] = False
        return first

    rewritten = rewrite_retrieval_query(
        query, scenario="fallback", vendor=vendor, trace_id=trace_id
    )
    trace["rewrite_applied"] = False
    if rewritten is None:
        trace["rewrite_reason"] = "rewrite_unavailable"
        return first

    second = _retrieve_once(
        db,
        query=rewritten,
        mode=mode,
        vendor=vendor,
        trace_id=trace_id,
        current_only=current_only,
    )
    chosen = second if second.top_score >= first.top_score else first
    result = QaRetrievalResult(
        evidences=chosen.evidences,
        top_score=chosen.top_score,
        trace=dict(chosen.trace),
    )
    result.trace.update(
        {
            "rewrite_applied": True,
            "rewrite_source": "fallback",
            "rewrite_original": query,
            "rewrite_rewritten": rewritten,
            "rewrite_kept_original": chosen is first,
            "attempt_scores": {
                "original": round(first.top_score, 4),
                "rewritten": round(second.top_score, 4),
            },
        }
    )
    return result


def _evidence(recall: _Recall, score: float) -> QaEvidence:
    payload = recall.point.payload or {}
    text = str(payload.get("parent_text") or payload.get("text") or "")
    return QaEvidence(
        kb_id=recall.kb_id,
        doc_id=int(payload.get("doc_id") or 0),
        file_name=str(payload.get("file_name") or ""),
        chunk_index=int(payload.get("chunk_index") or 0),
        point_id=str(recall.point.id),
        score=round(float(score), 6),
        text=text[:QA_EVIDENCE_MAX_CHARS],
    )


def dedupe_evidences(evidences: list[QaEvidence]) -> list[QaEvidence]:
    """按命中片段文本去重，保留分数更高的前序结果。

    父子分块下同一父块的不同子块会命中相同片段，展示时只保留一条。
    """
    deduped: list[QaEvidence] = []
    seen: set[str] = set()
    for item in evidences:
        text = re.sub(r"\s+", " ", item.text or "").strip()
        key = (
            f"text:{text}"
            if len(text) >= _EVIDENCE_TEXT_KEY_MIN
            else f"point:{item.doc_id}:{item.point_id}"
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped
