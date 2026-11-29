"""审核条目物化：翻译成功后把三类告警段写入 review_items。

进入审核条目的三种情况：
1. 源侧未识别（unknown_source）：连续未识别行聚合为一段；
   遇到注释（#）、视图退出/返回（quit/return）或已识别命令即切段
2. 目标侧无实现（missing_target_impl）：对应 renderer 告警 unsupported_entity
3. 源或目标侧未验证（unverified_impl）：实现 verified=false

条目哈希 item_hash = sha1(src_dev_id + dest_dev_id + source_text)，跨任务去重。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re

from sqlalchemy.orm import Session

from app.models import (
    CandidateStatus,
    Device,
    ReviewItem,
    ReviewItemType,
    ReviewStatus,
    TranslationTask,
)
from app.repositories.review_item_repository import ReviewItemRepository
from app.schemas import (
    CandidateEvidenceOut,
    ReviewDecisionOut,
    ReviewDecisionRecordOut,
    ReviewDecisionsPageOut,
    ReviewItemCandidateOut,
    ReviewItemOut,
    ReviewItemsPageOut,
    ReviewStatsOut,
    ReviewTargetOptionOut,
    TranslationResult,
)
from app.services.supplement_writer import (
    export_decision,
    load_candidate_evidences,
    remove_accepted_knowledge,
)
from app.translate_rule import get_registry
from app.translate_rule.models import split_optional_chunks
from app.translate_rule.parser import ParsedLine

logger = logging.getLogger(__name__)


def _candidate_brief(record) -> "ReviewItemCandidateOut | None":
    """最近一次候选记录为 successed 时，解析 response_json 生成展示摘要。"""
    if record is None or record.status != CandidateStatus.successed:
        return None
    try:
        payload = json.loads(record.response_json or "{}")
    except ValueError:
        payload = {}
    # 证据块来自 request_json 的结构化留存（存量记录无此字段则为空）
    try:
        request = json.loads(record.request_json or "{}")
    except ValueError:
        request = {}
    evidences = [
        CandidateEvidenceOut(
            no=int(item.get("no") or 0),
            file_name=str(item.get("file_name") or ""),
            section=str(item.get("section") or ""),
            score=float(item.get("score") or 0.0),
            text=str(item.get("text") or ""),
        )
        for item in request.get("step2_evidences") or []
        if isinstance(item, dict)
    ]
    return ReviewItemCandidateOut(
        pre_commands=list(payload.get("pre_commands") or []),
        view_path=list(payload.get("view_path") or []),
        reasoning=str(payload.get("reasoning") or ""),
        evidences=evidences,
    )

# 目标侧告警码 → 审核条目类型
_TYPE_BY_CODE = {
    "unsupported_entity": ReviewItemType.missing_target_impl,
    "unverified_impl": ReviewItemType.unverified_impl,
}

# 条目类型 → 说明文案（前端不再维护映射，直接展示 messages）
_TYPE_MESSAGES: dict[ReviewItemType, str] = {
    ReviewItemType.unknown_source: "未识别命令，保持原样输出，需要人工确认",
    ReviewItemType.missing_target_impl: "目标厂商缺少该实体的实现，建议沉淀补充规则",
    ReviewItemType.unverified_impl: "目标侧实现未经验证",
}


def _templatize(texts: list[str], params: dict[str, str]) -> list[str]:
    """把命令行中的参数值替换为 {参数名} 占位符。

    按取值长度降序替换；参数值前后不得是单词字符或点号，避免误伤子串
    （如参数值 1 不会命中 100 中的 1）。
    """
    if not params:
        return list(texts)
    replacements = sorted(
        ((value, name) for name, value in params.items() if value),
        key=lambda pair: len(pair[0]),
        reverse=True,
    )
    result: list[str] = []
    for text in texts:
        for value, name in replacements:
            text = re.sub(
                r"(?<![\w.])" + re.escape(value) + r"(?![\w.])",
                f"{{{name}}}",
                text,
            )
        result.append(text)
    return result


def _target_templates(
    registry, entity_id: str, vendor_key: str, device_type: str
) -> list[str]:
    """目标厂商 yaml 中该实体的命令段模板：视图命令在前，命令行按视图深度缩进。

    与生成候选回写的 target_text 同约定（视图命令不缩进、每层视图缩进 2 空格）；
    去掉可选片段 `[ ... ]` 的方括号；无实现或未提供 segments 时返回空。
    """
    impl = registry.resolve(vendor_key, device_type, entity_id)
    if impl is None or not impl.supported:
        return []
    templates: list[str] = []
    for segment in impl.segments:
        view_path = list(segment.path or [])
        indent = "  " * len(view_path)
        templates.extend(view_path)
        for line in segment.lines:
            try:
                chunks = split_optional_chunks(line.text)
            except ValueError:
                chunks = [(line.text, False)]
            text = " ".join(text for text, _optional in chunks)
            if text:
                templates.append(indent + text)
    return templates


def build_item_hash(
    src_dev_id: int | None, dest_dev_id: int | None, source_text: list[str]
) -> str:
    """条目哈希：设备对 + 源侧段文本，与去重唯一键一致。"""
    raw = json.dumps(
        [src_dev_id, dest_dev_id, *source_text],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def materialize_task_items(
    db: Session,
    task: TranslationTask,
    result: TranslationResult,
    parsed_lines: list[ParsedLine],
    *,
    source_device: Device | None = None,
    target_device: Device | None = None,
) -> int:
    """把一条已成功任务的告警段物化为审核条目，返回写入的段数。

    物化失败由调用方记录日志，不影响翻译主流程。
    """
    if task.user_id is None:
        return 0

    source_lines = [line.rstrip("\r") for line in task.source_text.split("\n")]
    src_dev_id = source_device.id if source_device is not None else None
    dest_dev_id = target_device.id if target_device is not None else None

    # 源行号 → 目标结果行下标：取目标文本与 tone
    source_to_target: dict[int, list[int]] = {}
    for index, src_no in enumerate(result.line_source_nos):
        if src_no is not None:
            source_to_target.setdefault(src_no, []).append(index)

    entity_by_id = {entity.id: entity for entity in result.entities}

    # 源行号 → 解析行：实体段写入时直接取行自带实体的参数还原 {参数名}
    lines_by_no = {line.no: line for line in parsed_lines}

    # 目标厂商档案：实体段写入时按 yaml 生成目标命令行模板
    registry = get_registry()
    target_vendor_key: str | None = None
    target_device_type: str | None = None
    if target_device is not None and target_device.vendor_en:
        target_vendor_key = target_device.vendor_en.strip().lower()
        target_device_type = target_device.device_type.value

    rows: list[dict] = []
    seen: set[str] = set()

    def _add_row(
        item_type: ReviewItemType,
        source_nos: list[int],
        entities_id: list[str] | None,
    ) -> None:
        # 段文本按源配置行号升序排列，保持源侧原始顺序（视图行在前）
        ordered = sorted(set(source_nos))
        texts = [
            source_lines[no - 1].rstrip()
            for no in ordered
            if 0 < no <= len(source_lines)
        ]
        if not texts:
            return
        # 命中实体的段：source_text 取行自带实体的参数还原 {参数名}
        stored_texts = texts
        if entities_id:
            entity_id = entities_id[0]
            for no in ordered:
                line = lines_by_no.get(no)
                if (
                    line is not None
                    and line.entity is not None
                    and line.entity.entity_id == entity_id
                ):
                    stored_texts = _templatize(texts, line.entity.params)
                    break
        # target_text 默认与参数化后的源文本一致；
        # 目标厂商存在该实体的 yaml 实现时，改用其命令行模板
        target_texts = stored_texts
        if entities_id and target_vendor_key and target_device_type:
            templates = _target_templates(
                registry, entities_id[0], target_vendor_key, target_device_type
            )
            if templates:
                target_texts = templates
        # 哈希按参数化后的文本计算，与存储内容口径一致
        item_hash = build_item_hash(src_dev_id, dest_dev_id, stored_texts)
        if item_hash in seen:
            return
        seen.add(item_hash)
        indexes = [i for no in ordered for i in source_to_target.get(no, [])]
        original_tone = (
            result.lines[indexes[-1]].tone if indexes else "warn"
        )
        rows.append(
            {
                "user_id": task.user_id,
                "item_hash": item_hash,
                "request_id": task.request_id,
                "src_dev_id": src_dev_id,
                "dest_dev_id": dest_dev_id,
                "source_text": stored_texts,
                "target_text": target_texts,
                "original_tone": original_tone,
                "type": item_type,
                "status": ReviewStatus.pending,
                "messages": [_TYPE_MESSAGES[item_type]],
                "entities_id": entities_id,
                "created_at": task.created_at,
            }
        )

    # 1) 源侧未识别：连续 other 行聚段，任何非 other 行（#/quit/return/已识别命令）切段
    run: list[int] = []
    for line in parsed_lines:
        if line.kind == "other":
            run.append(line.no)
        elif run:
            _add_row(ReviewItemType.unknown_source, run, None)
            run = []
    if run:
        _add_row(ReviewItemType.unknown_source, run, None)

    # 2/3) 目标侧无实现 / 未验证：按实体段写入
    for warning in result.warnings:
        item_type = _TYPE_BY_CODE.get(warning.code)
        if item_type is None:
            continue
        entity = entity_by_id.get(warning.entity_id or "")
        if entity is None:
            # 告警无实体 id 时按源行号反查：交集最大者优先，
            # 交集相同取覆盖更完整的实体（视图行归入含命令行的整段）
            warning_nos = set(warning.no)
            candidates = [
                e
                for e in result.entities
                if warning_nos.intersection(e.source_nos)
            ]
            entity = max(
                candidates,
                key=lambda e: (
                    len(warning_nos.intersection(e.source_nos)),
                    len(e.source_nos),
                ),
                default=None,
            )
        if entity is None:
            continue
        _add_row(item_type, list(entity.source_nos), [entity.id])

    if not rows:
        return 0
    ReviewItemRepository(db).upsert_many(rows)
    return len(rows)


def list_items_page(
    db: Session,
    *,
    user_id: int,
    page: int,
    page_size: int,
    target_vendor: str | None = None,
    target_model: str | None = None,
    item_type: str | None = None,
) -> ReviewItemsPageOut:
    """审核页分页读取：待审条目 + 全局统计 + 筛选项（只读，处置未实现）。"""
    repository = ReviewItemRepository(db)
    total = repository.count(
        user_id=user_id,
        dest_vendor=target_vendor,
        dest_model=target_model,
        item_type=item_type,
    )
    total_pages = max(1, math.ceil(total / page_size))
    actual_page = min(page, total_pages)
    rows = repository.list_page(
        user_id=user_id,
        dest_vendor=target_vendor,
        dest_model=target_model,
        item_type=item_type,
        offset=(actual_page - 1) * page_size,
        limit=page_size,
    )

    latest_records = repository.latest_candidates(
        [item.id for item, *_ in rows]
    )

    items = [
        ReviewItemOut(
            item_hash=item.item_hash,
            request_id=item.request_id,
            type=item.type.value,
            status=item.status.value,
            source_text=list(item.source_text or []),
            target_text=list(item.target_text or []),
            original_tone=item.original_tone,
            messages=list(item.messages or []),
            entities_id=list(item.entities_id or []) or None,
            candidate_status=(
                latest_records[item.id].status.value
                if item.id in latest_records
                else None
            ),
            candidate=_candidate_brief(latest_records.get(item.id)),
            source_vendor=source_vendor,
            source_model=source_model,
            target_vendor=target_vendor,
            target_model=target_model,
            created_at=item.created_at,
        )
        for item, source_vendor, source_model, target_vendor, target_model in rows
    ]

    status_counts = repository.stats(user_id)
    return ReviewItemsPageOut(
        items=items,
        total=total,
        page=actual_page,
        page_size=page_size,
        stats=ReviewStatsOut(
            pending=status_counts.get(ReviewStatus.pending, 0),
            accepted=status_counts.get(ReviewStatus.accepted, 0),
            rejected=status_counts.get(ReviewStatus.rejected, 0),
        ),
        target_options=[
            ReviewTargetOptionOut(vendor=vendor, model=model)
            for vendor, model in repository.list_target_options(user_id)
        ],
        type_options=repository.list_type_options(user_id),
    )


def _export_accepted_knowledge(
    db: Session,
    repository: ReviewItemRepository,
    item: ReviewItem,
    *,
    accepted_by: str | None,
) -> str | None:
    """采纳成功后回写补充知识库 yaml；失败返回说明文案，不阻断处置。"""
    source_device = db.get(Device, item.src_dev_id) if item.src_dev_id else None
    target_device = db.get(Device, item.dest_dev_id) if item.dest_dev_id else None
    if source_device is None or target_device is None:
        return None
    record = repository.latest_candidates([item.id]).get(item.id)
    evidences = load_candidate_evidences(record)
    return export_decision(
        item,
        source_vendor=(source_device.vendor_en or "").strip().lower(),
        source_device_type=source_device.device_type.value,
        target_vendor=(target_device.vendor_en or "").strip().lower(),
        target_device_type=target_device.device_type.value,
        evidences=evidences,
        accepted_by=accepted_by,
    )


def decide_item(
    db: Session,
    *,
    user_id: int,
    item_hash: str,
    action: str,
    source_text: list[str] | None = None,
    target_text: list[str] | None = None,
    candidate_id: int | None = None,
    accepted_by: str | None = None,
) -> ReviewDecisionOut:
    """处置审核条目：双写 review_items.status 与 review_decisions 留痕。

    action 取 accepted/rejected。采纳时可携带页面最新编辑：source_text/
    target_text 先落库，再以落库后的 target_text 逐行作为 dest_text 留痕
    （知识库回写也从 DB 文本反解）。撤销时按同一唯一键回写 pending 即可
    回到待审列表。采纳后回写补充知识库 yaml，失败不阻断处置。
    """
    repository = ReviewItemRepository(db)
    item = repository.get_by_hash(user_id=user_id, item_hash=item_hash)
    if item is None:
        raise LookupError("审核条目不存在")
    status = ReviewStatus(action)
    accepted = status == ReviewStatus.accepted
    dest_lines: list[str] | None = None
    if accepted:
        if source_text is not None:
            cleaned_source = [line for line in source_text if line.strip()]
            if cleaned_source:
                item.source_text = cleaned_source
        if target_text is not None:
            cleaned_target = [line for line in target_text if line.strip()]
            if cleaned_target:
                item.target_text = cleaned_target
                dest_lines = cleaned_target
    repository.upsert_decision(
        user_id=user_id,
        item_hash=item_hash,
        action=status,
        src_dev_id=item.src_dev_id,
        dest_dev_id=item.dest_dev_id,
        src_text=list(item.source_text or []),
        dest_text=dest_lines,
        candidate_id=candidate_id if accepted else None,
    )
    item.status = status
    db.commit()
    export_note = _export_accepted_knowledge(db, repository, item, accepted_by=accepted_by) if accepted else None
    if export_note:
        item.messages = list(item.messages or []) + [export_note]
        db.commit()
    out_item = get_item(db, user_id=user_id, item_hash=item_hash)
    assert out_item is not None
    status_counts = repository.stats(user_id)
    return ReviewDecisionOut(
        item=out_item,
        stats=ReviewStatsOut(
            pending=status_counts.get(ReviewStatus.pending, 0),
            accepted=status_counts.get(ReviewStatus.accepted, 0),
            rejected=status_counts.get(ReviewStatus.rejected, 0),
        ),
    )


def get_item(db: Session, *, user_id: int, item_hash: str) -> ReviewItemOut | None:
    """读取单个审核条目（含最近一次候选状态），供前端局部刷新。"""
    repository = ReviewItemRepository(db)
    item = repository.get_by_hash(user_id=user_id, item_hash=item_hash)
    if item is None:
        return None
    candidate_status = repository.latest_candidates([item.id]).get(item.id)
    source_device = db.get(Device, item.src_dev_id) if item.src_dev_id else None
    target_device = db.get(Device, item.dest_dev_id) if item.dest_dev_id else None
    return ReviewItemOut(
        item_hash=item.item_hash,
        request_id=item.request_id,
        type=item.type.value,
        status=item.status.value,
        source_text=list(item.source_text or []),
        target_text=list(item.target_text or []),
        original_tone=item.original_tone,
        messages=list(item.messages or []),
        entities_id=list(item.entities_id or []) or None,
        candidate_status=(
            candidate_status.status.value if candidate_status else None
        ),
        candidate=_candidate_brief(candidate_status),
        source_vendor=source_device.vendor if source_device else "",
        source_model=source_device.model if source_device else "",
        target_vendor=target_device.vendor if target_device else "",
        target_model=target_device.model if target_device else "",
        created_at=item.created_at,
    )


def list_decision_history(
    db: Session,
    *,
    user_id: int,
    action: str | None = None,
    keyword: str | None = None,
    page: int = 1,
    page_size: int = 10,
) -> ReviewDecisionsPageOut:
    """分页读取审核处置留痕（审核记录抽屉），按处置时间倒序。

    action 取 accepted/rejected，缺省为全部；keyword 匹配条目源命令文本。
    """
    repository = ReviewItemRepository(db)
    status = ReviewStatus(action) if action else None
    rows, total = repository.list_decisions(
        user_id=user_id,
        action=status,
        keyword=keyword or None,
        offset=(page - 1) * page_size,
        limit=page_size,
    )
    items = [
        ReviewDecisionRecordOut(
            item_hash=decision.item_hash,
            action=decision.action.value,
            src_text=[str(line) for line in (decision.src_text or [])],
            dest_text=(
                [str(line) for line in decision.dest_text] if decision.dest_text else None
            ),
            candidate_id=decision.candidate_id,
            source_vendor=source_vendor,
            source_model=source_model,
            target_vendor=target_vendor,
            target_model=target_model,
            created_at=decision.created_at,
            updated_at=decision.updated_at,
        )
        for decision, source_vendor, source_model, target_vendor, target_model in rows
    ]
    return ReviewDecisionsPageOut(items=items, total=total, page=page, page_size=page_size)


def _device_keys(db: Session, item: ReviewItem) -> tuple[str, str, str, str]:
    """条目关联的 (源厂商, 源 device_type, 目标厂商, 目标 device_type)。"""
    source_device = db.get(Device, item.src_dev_id) if item.src_dev_id else None
    target_device = db.get(Device, item.dest_dev_id) if item.dest_dev_id else None
    return (
        (source_device.vendor_en or "").strip().lower() if source_device else "",
        source_device.device_type.value if source_device else "",
        (target_device.vendor_en or "").strip().lower() if target_device else "",
        target_device.device_type.value if target_device else "",
    )


def revoke_decision(db: Session, *, user_id: int, item_hash: str) -> ReviewItemOut:
    """撤销审核处置：删除 review_decisions 记录，条目回到待审列表。

    同时回滚采纳时产生的知识库变更：删除补充 yaml（unknown_source/
    missing_target_impl）或把 vendors yaml 的 verified 翻转回 false
    （unverified_impl）。回滚失败写入条目 messages，不阻断撤销。
    """
    repository = ReviewItemRepository(db)
    item = repository.get_by_hash(user_id=user_id, item_hash=item_hash)
    if item is None:
        raise LookupError("审核条目不存在")
    repository.delete_decision(user_id=user_id, item_hash=item_hash)
    repository.reset_item_pending(user_id=user_id, item_hash=item_hash)
    db.refresh(item)

    source_vendor, source_device_type, target_vendor, target_device_type = _device_keys(
        db, item
    )
    note = remove_accepted_knowledge(
        item,
        source_vendor=source_vendor,
        source_device_type=source_device_type,
        target_vendor=target_vendor,
        target_device_type=target_device_type,
    )
    if note:
        item.messages = [*(item.messages or []), note]
        db.commit()
        db.refresh(item)
    out = get_item(db, user_id=user_id, item_hash=item_hash)
    if out is None:  # 理论不可达（条目刚确认存在）
        raise LookupError("审核条目不存在")
    return out
