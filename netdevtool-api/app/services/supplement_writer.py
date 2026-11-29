"""审核采纳后回写知识库 yaml。

按条目类型分流：
- unverified_impl：直接翻转 vendors yaml 的 verified 为 true
- missing_target_impl：写 supplements/impls/{目标厂商}/{device_type}/{entity_id}.yaml
- unknown_source：写 supplements/{源厂商}/{device_type}/ext_{slug}.yaml（源+目标同文件）

目标命令统一从条目的缩进文本（target_text）反解：视图命令在前、命令行按
视图深度缩进——用户可能在页面上修改过目标命令，DB 文本是唯一可信来源。
不组装 pre_commands（与命令段无对应关系，也不从候选 response_json 读取）。
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from pathlib import Path

import yaml

from app.models import CandidateStatus, ReviewItem, ReviewItemType
from app.translate_rule.loader import default_knowledge_dir
from app.translate_rule.models import SupplementEntry

logger = logging.getLogger(__name__)

_TYPE_LABELS = {
    ReviewItemType.unknown_source.value: "源侧未识别",
    ReviewItemType.missing_target_impl.value: "目标侧无实现",
    ReviewItemType.unverified_impl.value: "实现未验证",
}


def export_decision(
    item: ReviewItem,
    *,
    source_vendor: str,
    source_device_type: str,
    target_vendor: str,
    target_device_type: str,
    evidences: list[dict] | None = None,
    accepted_by: str | None = None,
) -> str | None:
    """按条目类型回写知识库 yaml，返回错误信息（成功返回 None）。

    单个环节失败不抛异常，调用方把错误追加到条目说明即可。
    """
    item_type = item.type.value if isinstance(item.type, ReviewItemType) else item.type
    try:
        if item_type == ReviewItemType.unverified_impl.value:
            return _mark_vendor_verified(
                entity_id=_first_entity(item),
                vendor=target_vendor,
                device_type=target_device_type,
            )
        if item_type == ReviewItemType.missing_target_impl.value:
            return _write_impl_supplement(
                item,
                entity_id=_first_entity(item),
                vendor=target_vendor,
                device_type=target_device_type,
                evidences=evidences,
                accepted_by=accepted_by,
            )
        if item_type == ReviewItemType.unknown_source.value:
            return _write_entry_supplement(
                item,
                source_vendor=source_vendor,
                source_device_type=source_device_type,
                target_vendor=target_vendor,
                target_device_type=target_device_type,
                evidences=evidences,
                accepted_by=accepted_by,
            )
        return f"条目类型 {item_type} 不支持写入补充知识库"
    except Exception as exc:  # noqa: BLE001  写文件失败不能阻断采纳
        logger.warning("event=supplement_export_failed item=%s type=%s error=%s", item.item_hash, item_type, exc)
        return f"知识库回写失败：{exc}"


# ---------------------------- 公共小工具 ----------------------------


def _first_entity(item: ReviewItem) -> str | None:
    entity_ids = list(item.entities_id or [])
    return entity_ids[0] if entity_ids else None


def _slug_from_command(lines: list[str]) -> str:
    """取首条命令的语义 token 生成 slug：monitor-link group {id} → monitor_link_group。"""
    first = re.sub(r"\{[^}]*\}", "", lines[0])
    tokens = [token.replace("-", "_").lower() for token in re.findall(r"[A-Za-z][\w-]*", first)]
    if not tokens:
        raise ValueError(f"无法从命令生成语义名：{lines[0]!r}")
    return "_".join(tokens[:3])


def _sanitize_template(template: str) -> str:
    """把模板里的占位符名规范化为合法标识符（连字符等转下划线）。

    知识库加载用 `{\\w+}` 识别占位符，LLM 输出常照抄手册术语
    （如 {interface-type}），带连字符会被当成字面量导致命令永远匹配不上。
    """
    return re.sub(
        r"\{([^{}]+)\}",
        lambda matched: "{" + re.sub(r"\W", "_", matched.group(1)) + "}",
        template,
    )


def _accepted_at() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _source_refs(evidences: list[dict] | None) -> list[str]:
    refs: list[str] = []
    for evidence in evidences or []:
        name = evidence.get("file_name") or ""
        section = evidence.get("section") or ""
        ref = f"{name}：{section}" if section else name
        if ref and ref not in refs:
            refs.append(ref)
    return refs


def _split_target_text(target_text: list[str]) -> tuple[list[str], list[str]]:
    """从缩进文本反解 (view_path, lines)：首个缩进行之前为视图命令。"""
    for index, line in enumerate(target_text):
        if line[:1].isspace():
            indent = len(line) - len(line.lstrip())
            view_path = target_text[:index]
            lines = [
                text[indent:] if text.startswith(" " * indent) else text.lstrip()
                for text in target_text[index:]
            ]
            return view_path, lines
    return [], list(target_text)


def _target_parts(item: ReviewItem) -> tuple[list[str], list[str]]:
    """目标侧 (view_path, lines)：统一从缩进文本反解，不读候选、不组装 pre_commands。"""
    view_path, lines = _split_target_text(list(item.target_text or []))
    return view_path, lines


def _dump_yaml(payload: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    logger.info("event=supplement_written path=%s", path)


# ---------------------------- 三种类型的落盘 ----------------------------


def _mark_vendor_verified(*, entity_id: str | None, vendor: str, device_type: str) -> str | None:
    """把 vendors/{vendor}/{device_type}/{entity_id}.yaml 的 verified 翻转为 true。"""
    if not entity_id:
        raise ValueError("条目缺少实体 id")
    path = default_knowledge_dir() / "vendors" / vendor / device_type / f"{entity_id}.yaml"
    if not path.is_file():
        raise FileNotFoundError(path)
    text = path.read_text(encoding="utf-8")
    replaced, count = re.subn(r"(?m)^verified:\s*false\s*$", "verified: true", text, count=1)
    if count == 0:
        raise ValueError(f"{path.name} 中未找到 verified: false")
    path.write_text(replaced, encoding="utf-8")
    logger.info("event=vendor_verified_flipped path=%s entity=%s", path, entity_id)
    return None


def _item_description(item: ReviewItem) -> str | None:
    """取审核条目说明中的首条非空文案作为 yaml 的 description。"""
    for message in item.messages or []:
        if message and str(message).strip():
            return str(message).strip()
    return None


def remove_accepted_knowledge(
    item: ReviewItem,
    *,
    source_vendor: str,
    source_device_type: str,
    target_vendor: str,
    target_device_type: str,
) -> str | None:
    """撤销采纳时回滚知识库：删除产生的 yaml 或把 verified 翻转回 false。

    与 export_decision 的路径/slug 规则严格对称；失败返回错误说明
    （由调用方写入条目 messages），不抛异常。
    """
    item_type = item.type.value if isinstance(item.type, ReviewItemType) else str(item.type)
    try:
        if item_type == ReviewItemType.unverified_impl.value:
            return _unmark_vendor_verified(
                entity_id=_first_entity(item),
                vendor=target_vendor,
                device_type=target_device_type,
            )
        if item_type == ReviewItemType.missing_target_impl.value:
            entity_id = _first_entity(item)
            if not entity_id:
                raise ValueError("条目缺少实体 id")
            path = (
                default_knowledge_dir()
                / "supplements" / "impls" / target_vendor / target_device_type / f"{entity_id}.yaml"
            )
            if path.is_file():
                path.unlink()
                logger.info("event=supplement_removed path=%s", path)
            return None
        if item_type == ReviewItemType.unknown_source.value:
            source_view, source_lines = _split_target_text(
                [line for line in (item.source_text or []) if line.strip()]
            )
            if not source_lines:
                raise ValueError("源命令为空，无法定位补充条目文件")
            slug = _slug_from_command(source_view + source_lines)
            path = (
                default_knowledge_dir()
                / "supplements" / source_vendor / source_device_type / f"ext_{slug}.yaml"
            )
            if path.is_file():
                path.unlink()
                logger.info("event=supplement_removed path=%s", path)
            return None
        return None
    except Exception as exc:
        logger.warning("event=supplement_revoke_failed item=%s error=%s", item.item_hash, exc)
        return f"撤销知识库回滚失败：{exc}"


def _unmark_vendor_verified(
    *, entity_id: str | None, vendor: str, device_type: str
) -> str | None:
    """撤销时把 vendors/{vendor}/{device_type}/{entity_id}.yaml 的 verified 翻转回 false。

    文件不存在或已是 false 时视为幂等成功。
    """
    if not entity_id:
        raise ValueError("条目缺少实体 id")
    path = default_knowledge_dir() / "vendors" / vendor / device_type / f"{entity_id}.yaml"
    if not path.is_file():
        logger.info("event=vendor_yaml_missing path=%s", path)
        return None
    text = path.read_text(encoding="utf-8")
    replaced, count = re.subn(r"(?m)^verified:\s*true\s*$", "verified: false", text, count=1)
    if count == 0:
        return None
    path.write_text(replaced, encoding="utf-8")
    logger.info("event=vendor_verified_reverted path=%s entity=%s", path, entity_id)
    return None


def _write_impl_supplement(
    item: ReviewItem,
    *,
    entity_id: str | None,
    vendor: str,
    device_type: str,
    evidences: list[dict] | None,
    accepted_by: str | None,
) -> str | None:
    """missing_target_impl：supplements/impls 下补充既有实体的目标实现。"""
    if not entity_id:
        raise ValueError("条目缺少实体 id")
    view_path, lines = _target_parts(item)
    if not lines:
        raise ValueError("目标命令为空，无法写入补充实现")
    payload = {
        "extends": entity_id,
        "supported": True,
        # 每条成员命令独立成段（共享视图），避免实例间参数交叉
        "segments": [
            {"path": view_path, "lines": [{"text": line}]}
            for line in lines
        ],
        "verified": True,
        "sources": _source_refs(evidences),
    }
    description = _item_description(item)
    if description:
        payload["description"] = description
    path = (
        default_knowledge_dir()
        / "supplements" / "impls" / vendor / device_type / f"{entity_id}.yaml"
    )
    _dump_yaml(payload, path)
    return None


def _write_entry_supplement(
    item: ReviewItem,
    *,
    source_vendor: str,
    source_device_type: str,
    target_vendor: str,
    target_device_type: str,
    evidences: list[dict] | None,
    accepted_by: str | None,
) -> str | None:
    """unknown_source：supplements 下合成 ext_* 实体（源+目标同文件）。

    源/目标统一按缩进层次反解：视图命令在前（不缩进），命令行按视图深度缩进。
    """
    source_view, source_lines = _split_target_text(
        [line for line in (item.source_text or []) if line.strip()]
    )
    if not source_lines:
        raise ValueError("源命令为空，无法写入补充条目")
    view_path, target_lines = _target_parts(item)
    if not target_lines:
        raise ValueError("目标命令为空，无法写入补充条目")
    # 占位符名规范化为合法标识符（连字符 → 下划线），否则加载层不识别
    source_view = [_sanitize_template(line) for line in source_view]
    source_lines = [_sanitize_template(line) for line in source_lines]
    view_path = [_sanitize_template(line) for line in view_path]
    target_lines = [_sanitize_template(line) for line in target_lines]
    slug = _slug_from_command(source_view + source_lines)
    parameter_names = sorted(
        {
            name
            for line in [*source_view, *source_lines]
            for name in re.findall(r"\{([^{}]+)\}", line)
        }
    )
    entry_payload: dict = {
        "id": f"ext_{slug}",
        "source": {
            "vendor": source_vendor,
            "device_type": source_device_type,
            "view_path": source_view,
            "command": source_lines,
            "parameters": {name: {"type": "string"} for name in parameter_names},
        },
        "target": {
            "vendor": target_vendor,
            "device_type": target_device_type,
            "view_path": view_path,
            "command": target_lines,
        },
        "origin": "review_accept",
        "verified": True,
        "accepted_by": accepted_by,
        "accepted_at": _accepted_at(),
        "sources": _source_refs(evidences),
        "cases": [
            {"source": source_view[0] if source_view else source_lines[0], "target": target_lines[0]},
        ],
    }
    description = _item_description(item)
    if description:
        entry_payload["description"] = description
    entry = SupplementEntry.model_validate(entry_payload)
    path = (
        default_knowledge_dir()
        / "supplements" / source_vendor / source_device_type / f"{entry.id}.yaml"
    )
    _dump_yaml(entry.model_dump(mode="json", exclude_none=True), path)
    return None


def load_candidate_evidences(record) -> list[dict]:
    """解析最近一次候选留痕的 step2_evidences（回写 yaml 的 sources 字段）。"""
    if record is None or record.status != CandidateStatus.successed:
        return []
    try:
        request = json.loads(record.request_json) if record.request_json else None
        return list((request or {}).get("step2_evidences") or [])
    except (TypeError, ValueError):
        return []
