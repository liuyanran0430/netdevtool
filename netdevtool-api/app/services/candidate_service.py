"""生成候选：审核条目 → RAG 手册证据 → 两步 LLM 结构化输出。

两种条目类型：
- unknown_source：第一步解析源命令（RAG 查源厂商手册），第二步生成目标命令段
- missing_target_impl：复用第二步；功能说明取实体 description，命令段为 source_text

过程留痕 supplement_candidates（processing → successed/failed），失败不影响审核页。
"""

from __future__ import annotations

import json
import logging

from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import settings
from app.llm.chain import invoke_structured
from app.models import (
    CandidateStatus,
    ChatQuestionMode,
    Device,
    ReviewItem,
    ReviewItemType,
    SupplementCandidate,
)
from app.rag.candidate_prompts import (
    QUERY_REWRITE_HUMAN,
    QUERY_REWRITE_PROMPT,
    SOURCE_ANALYSIS_HUMAN,
    SOURCE_ANALYSIS_PROMPT,
    TARGET_DRAFT_HUMAN,
    TARGET_DRAFT_PROMPT,
)
from app.rag.qa_prompts import render_evidence
from app.rag.qa_retriever import QaEvidence, retrieve_for_qa
from app.repositories.review_item_repository import ReviewItemRepository
from app.schemas import ReviewCandidateOut
from app.services.ai_billing import llm_run
from app.translate_rule import get_registry

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 180.0


class CandidateGenerationError(Exception):
    """生成候选失败（证据缺失 / LLM 异常），message 面向用户。"""


class SourceAnalysis(BaseModel):
    """第一步输出：源命令段解析。"""

    description: str = Field(..., description="一行功能说明")
    view_path: list[str] = Field(
        default_factory=list,
        description="源命令段的视图命令（创建/进入配置对象），可多级，无视图时为空",
    )
    command_lines: list[str] = Field(
        ..., min_length=1, description="视图内命令行（不含视图命令），{参数名} 格式"
    )
    notes: str | None = Field(default=None, description="视图路径/前置命令等补充说明")


class TargetDraft(BaseModel):
    """第二步输出：目标厂商命令段草稿。"""

    target_lines: list[str] = Field(
        default_factory=list,
        description="view_path 对应视图内的命令行，{参数名} 格式；证据不足时可为空",
    )
    pre_commands: list[str] = Field(
        default_factory=list, description="与命令段无对应关系的前置命令"
    )
    view_path: list[str] = Field(
        default_factory=list,
        description="创建/进入命令段配置对象的视图命令，可多级",
    )
    reasoning: str = Field(default="", description="生成依据")


class RewrittenQuery(BaseModel):
    """查询改写输出：跨厂商术语的功能描述检索词。"""

    query: str = Field(..., description="改写后的检索查询")


def _vendor_key(device: Device) -> str:
    if not device.vendor_en:
        raise CandidateGenerationError(
            f"设备档案缺少厂商英文名：{device.vendor} {device.model}"
        )
    return device.vendor_en.strip().lower()


def _retrieve_evidences(db: Session, query: str, vendor: str) -> list[QaEvidence]:
    """检索厂商配置命令参考库（只取 status=current 版本），返回证据列表。"""
    result = retrieve_for_qa(
        db,
        query=query,
        mode=ChatQuestionMode.command.value,
        vendor=vendor,
        current_only=True,
        allow_rewrite=False,
    )
    return list(result.evidences)


def _evidence_section(text: str) -> str:
    """从证据正文提取章节名：标题路径行或首个 markdown 标题。"""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip()
        if ">" in stripped and len(stripped) <= 100:
            return stripped
    return ""


def _join_target_lines(view_path: list[str], target_lines: list[str]) -> list[str]:
    """视图命令在前，命令行按视图深度缩进（每层 2 空格），逐行存储。"""
    indent = "  " * len(view_path)
    return [*view_path, *(indent + line for line in target_lines)]


def generate_candidate(
    db: Session,
    *,
    user_id: int,
    item_hash: str,
    source_text: list[str] | None = None,
) -> ReviewCandidateOut:
    """为审核条目生成目标厂商候选命令段，全程留痕 supplement_candidates。

    source_text 为页面最新修改的源命令：先落库再生成，保证第一步解析
    使用的是用户看到的文本。item_hash 为静态标识，不随文本修改重算。
    """
    item = ReviewItemRepository(db).get_by_hash(user_id=user_id, item_hash=item_hash)
    if item is None:
        raise CandidateGenerationError("审核条目不存在")
    if source_text is not None:
        cleaned = [line for line in source_text if line.strip()]
        if cleaned:
            item.source_text = cleaned
            db.commit()
    if item.type not in {
        ReviewItemType.unknown_source,
        ReviewItemType.missing_target_impl,
    }:
        raise CandidateGenerationError("该条目类型不支持生成候选")

    source_device = db.get(Device, item.src_dev_id) if item.src_dev_id else None
    target_device = db.get(Device, item.dest_dev_id) if item.dest_dev_id else None
    if source_device is None:
        raise CandidateGenerationError("条目缺少源设备档案")
    if target_device is None:
        raise CandidateGenerationError("条目缺少目标设备档案")
    source_vendor = _vendor_key(source_device)
    target_vendor = _vendor_key(target_device)

    candidate = SupplementCandidate(
        review_item_id=item.id, status=CandidateStatus.processing
    )
    db.add(candidate)
    db.commit()
    db.refresh(candidate)

    request_trace: dict = {"item_hash": item_hash, "type": item.type.value}
    source_analysis: SourceAnalysis | None = None
    target_draft: TargetDraft
    # LLM 用量与耗时计入 ai_runs（biz_type=review_candidate），异常自动落 failed 记录
    with llm_run(biz_type="review_candidate", trace_id=item_hash) as usages:
        try:
            source_text = list(item.source_text or [])

            # 第一步：解析源命令段（仅源侧未识别）
            if item.type == ReviewItemType.unknown_source:
                query = "\n".join(source_text)
                request_trace["step1_query"] = query
                request_trace["step1_vendor"] = source_vendor
                evidences = _retrieve_evidences(db, query, source_vendor)
                if not evidences:
                    raise CandidateGenerationError(
                        f"手册库未检索到与该命令相关的内容（厂商：{source_vendor}）"
                    )
                evidence = render_evidence(evidences)
                request_trace["step1_evidence"] = evidence
                call = invoke_structured(
                    ChatPromptTemplate.from_messages(
                        [("system", SOURCE_ANALYSIS_PROMPT), ("human", SOURCE_ANALYSIS_HUMAN)]
                    ),
                    {
                        "vendor": source_device.vendor_en,
                        "command": query,
                        "evidence": evidence,
                    },
                    SourceAnalysis,
                    timeout=_TIMEOUT_SECONDS,
                    model_name=settings.CHAT_QA_MODEL or None,
                )
                usages.append(call.usage)
                source_analysis = call.payload
                request_trace["step1_response"] = call.payload.model_dump()

            # 第二步：生成目标厂商命令段（两种类型复用）
            if item.type == ReviewItemType.unknown_source and source_analysis:
                description = source_analysis.description
                # 命令段含视图结构（视图命令在前、命令行缩进），便于第二步对齐
                command = "\n".join(
                    _join_target_lines(source_analysis.view_path, source_analysis.command_lines)
                )
                if source_analysis.notes:
                    command += f"\n（补充：{source_analysis.notes}）"
            else:
                entity_ids = list(item.entities_id or [])
                entity = (
                    get_registry().get_entity(entity_ids[0]) if entity_ids else None
                )
                if entity is None or not entity.description:
                    raise CandidateGenerationError(
                        f"实体定义缺失或无 description：{entity_ids}"
                    )
                description = entity.description
                command = "\n".join(source_text)
            # 检索串以功能描述为主：描述是厂商中立的语义，能跨术语
            # （如 monitor-link vs linkgroup）命中目标厂商手册；命令原文
            # 不进检索串，避免源厂商术语污染词法匹配，仅作为 LLM 输入
            step2_query = description
            request_trace["step2_query"] = step2_query
            request_trace["step2_command"] = command
            request_trace["step2_vendor"] = target_vendor
            evidences = _retrieve_evidences(db, step2_query, target_vendor)
            if not evidences:
                # 术语差异可能让描述查询也零召回：LLM 改写查询（去掉源厂商
                # 命令术语，换成功能/同义词描述）后再检索一轮
                rewrite_call = invoke_structured(
                    ChatPromptTemplate.from_messages(
                        [("system", QUERY_REWRITE_PROMPT), ("human", QUERY_REWRITE_HUMAN)]
                    ),
                    {
                        "vendor": target_device.vendor_en,
                        "description": description,
                        "command": command,
                    },
                    RewrittenQuery,
                    timeout=_TIMEOUT_SECONDS,
                    model_name=settings.CHAT_INTENT_MODEL or settings.CHAT_QA_MODEL or None,
                )
                usages.append(rewrite_call.usage)
                rewritten = rewrite_call.payload.query.strip()
                if not rewritten:
                    raise CandidateGenerationError(
                        f"手册库未检索到与该命令相关的内容（厂商：{target_vendor}）"
                    )
                request_trace["step2_query_rewritten"] = rewritten
                evidences = _retrieve_evidences(db, rewritten, target_vendor)
            if not evidences:
                raise CandidateGenerationError(
                    f"手册库未检索到与该命令相关的内容（厂商：{target_vendor}）"
                )
            evidence = render_evidence(evidences)
            request_trace["step2_evidences"] = [
                {
                    "no": no,
                    "file_name": ev.file_name,
                    "section": _evidence_section(ev.text),
                    "score": ev.score,
                    "text": ev.text,
                }
                for no, ev in enumerate(evidences, start=1)
            ]
            request_trace["step2_evidence"] = evidence
            call = invoke_structured(
                ChatPromptTemplate.from_messages(
                    [("system", TARGET_DRAFT_PROMPT), ("human", TARGET_DRAFT_HUMAN)]
                ),
                {
                    "vendor": target_device.vendor_en,
                    "description": description,
                    "command": command,
                    "evidence": evidence,
                },
                TargetDraft,
                timeout=_TIMEOUT_SECONDS,
                model_name=settings.CHAT_QA_MODEL or None,
            )
            usages.append(call.usage)
            target_draft = call.payload
            if not target_draft.target_lines:
                raise CandidateGenerationError(
                    "目标厂商手册未检索到可用的命令语法，请补充手册后重试"
                )
            request_trace["step2_response"] = call.payload.model_dump()

            # 回写审核条目（前端刷新列表后从库中读取）：
            # source_text 用第一步抽取的参数化命令行（未知命令段）；
            # target_text 用 view_path + 按视图深度缩进的 target_lines；
            # 功能说明重写 messages（unknown_source=第一步输出，
            # missing_target_impl=实体 description），不保留类型默认文案
            if item.type == ReviewItemType.unknown_source and source_analysis:
                # 视图命令在前、命令行按视图深度缩进（每层 2 空格），与
                # target_text 同约定，采纳回写 yaml 时按缩进反解 view_path/command
                item.source_text = _join_target_lines(
                    source_analysis.view_path, source_analysis.command_lines
                )
            if description:
                item.messages = [description]
            item.target_text = _join_target_lines(
                target_draft.view_path, target_draft.target_lines
            )

            candidate.request_json = json.dumps(request_trace, ensure_ascii=False)
            candidate.response_json = json.dumps(
                target_draft.model_dump(), ensure_ascii=False
            )
            candidate.status = CandidateStatus.successed
            db.commit()
            db.refresh(candidate)
        except CandidateGenerationError as exc:
            candidate.status = CandidateStatus.failed
            # 失败原因写入条目说明，前端"说明："行直接可见
            item.messages = [str(exc)]
            # 失败也保留已收集到的检索输入与提示词，便于排查
            candidate.request_json = json.dumps(request_trace, ensure_ascii=False)
            candidate.response_json = json.dumps({"error": str(exc)}, ensure_ascii=False)
            db.commit()
            raise
        except Exception as exc:  # noqa: BLE001  LLM/检索异常统一留痕后抛出
            logger.warning("生成候选失败 item_hash=%s: %s", item_hash, exc)
            candidate.status = CandidateStatus.failed
            # 失败原因写入条目说明，前端"说明："行直接可见
            item.messages = [f"生成候选失败：{exc}"]
            candidate.request_json = json.dumps(request_trace, ensure_ascii=False)
            candidate.response_json = json.dumps({"error": str(exc)}, ensure_ascii=False)
            db.commit()
            raise CandidateGenerationError(f"生成候选失败：{exc}") from exc

    return ReviewCandidateOut(
        id=candidate.id,
        item_hash=item_hash,
        status=candidate.status.value,
        description=source_analysis.description if source_analysis else None,
        source_lines=list(source_analysis.command_lines) if source_analysis else None,
        notes=source_analysis.notes if source_analysis else None,
        target_lines=list(target_draft.target_lines),
        pre_commands=list(target_draft.pre_commands),
        view_path=list(target_draft.view_path),
        reasoning=target_draft.reasoning,
        created_at=candidate.created_at,
    )
