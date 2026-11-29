"""审核采纳回写知识库 yaml：verified 翻转、impls 补充、ext_* 条目、缩进反解。"""

from pathlib import Path
from types import SimpleNamespace

import yaml

from app.models import ReviewItemType
from app.services import supplement_writer
from app.services.supplement_writer import (
    _split_target_text,
    export_decision,
    remove_accepted_knowledge,
)
from app.translate_rule.models import Implementation, SupplementEntry, SupplementSource


def make_item(item_type: ReviewItemType, **kwargs) -> SimpleNamespace:
    return SimpleNamespace(
        item_hash="hash-1",
        type=item_type,
        source_text=kwargs.get("source_text", []),
        target_text=kwargs.get("target_text", []),
        messages=kwargs.get("messages", []),
        entities_id=kwargs.get("entities_id"),
    )


def set_knowledge_root(monkeypatch, root: Path) -> None:
    monkeypatch.setattr(supplement_writer, "default_knowledge_dir", lambda: root)


def test_split_target_text_reverses_indent() -> None:
    view, lines = _split_target_text(["ospf 1", "  area 0", "  network 10.0.0.0"])
    assert view == ["ospf 1"]
    assert lines == ["area 0", "network 10.0.0.0"]

    view, lines = _split_target_text(["standalone line"])
    assert view == []
    assert lines == ["standalone line"]


def test_supplement_source_accepts_multiline_command() -> None:
    source = SupplementSource.model_validate(
        {"vendor": "huawei", "device_type": "switch", "command": "ospf 1\narea 0"}
    )
    assert source.command == ["ospf 1", "area 0"]


def test_export_unverified_impl_flips_verified(tmp_path: Path, monkeypatch) -> None:
    set_knowledge_root(monkeypatch, tmp_path)
    vendor_dir = tmp_path / "vendors" / "zte" / "switch"
    vendor_dir.mkdir(parents=True)
    yaml_file = vendor_dir / "ospf_process.yaml"
    yaml_file.write_text("entity_id: ospf_process\nverified: false\n", encoding="utf-8")

    item = make_item(ReviewItemType.unverified_impl, entities_id=["ospf_process"])
    note = export_decision(
        item,
        source_vendor="huawei",
        source_device_type="switch",
        target_vendor="zte",
        target_device_type="switch",
    )

    assert note is None
    assert "verified: true" in yaml_file.read_text(encoding="utf-8")


def test_export_missing_target_impl_writes_impl_yaml(
    tmp_path: Path, monkeypatch
) -> None:
    set_knowledge_root(monkeypatch, tmp_path)
    item = make_item(
        ReviewItemType.missing_target_impl,
        entities_id=["ospf_process"],
        target_text=["ospf 1", "  area 0"],
        messages=["OSPF 进程配置，目标厂商缺失对应实现"],
    )

    note = export_decision(
        item,
        source_vendor="huawei",
        source_device_type="switch",
        target_vendor="zte",
        target_device_type="switch",
        evidences=[{"file_name": "zte-manual.pdf", "section": "OSPF 配置"}],
        accepted_by="tester",
    )

    assert note is None
    path = tmp_path / "supplements" / "impls" / "zte" / "switch" / "ospf_process.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert raw["description"] == "OSPF 进程配置，目标厂商缺失对应实现"
    assert raw["segments"][0]["path"] == ["ospf 1"]
    assert raw["segments"][0]["lines"] == [{"text": "area 0"}]
    extends = raw.pop("extends")
    impl = Implementation.model_validate(
        {**raw, "entity_id": extends, "vendor": "zte", "device_type": "switch"}
    )
    assert impl.verified is True
    assert impl.sources == ["zte-manual.pdf：OSPF 配置"]


def test_export_unknown_source_writes_entry_yaml(tmp_path: Path, monkeypatch) -> None:
    set_knowledge_root(monkeypatch, tmp_path)
    item = make_item(
        ReviewItemType.unknown_source,
        source_text=["link-group {group_id} mode manual"],
        target_text=["link-group {group_id}", "  link group {group_id} mode manual"],
        messages=["链路聚合组的手工模式配置"],
    )

    note = export_decision(
        item,
        source_vendor="huawei",
        source_device_type="switch",
        target_vendor="zte",
        target_device_type="switch",
        evidences=[{"file_name": "manual.pdf", "section": "link-group"}],
        accepted_by="tester",
    )

    assert note is None
    path = tmp_path / "supplements" / "huawei" / "switch" / "ext_link_group_mode_manual.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    entry = SupplementEntry.model_validate(raw)
    assert entry.description == "链路聚合组的手工模式配置"
    assert entry.id == "ext_link_group_mode_manual"
    assert entry.source.command == ["link-group {group_id} mode manual"]
    # view_path/lines 统一从缩进文本反解，不组装 pre_commands
    assert entry.target.view_path == ["link-group {group_id}"]
    assert entry.target.command == ["link group {group_id} mode manual"]
    assert entry.target.pre_commands == []
    assert entry.verified is True
    assert entry.accepted_by == "tester"


def test_export_unknown_source_splits_source_view_by_indent(tmp_path: Path, monkeypatch) -> None:
    set_knowledge_root(monkeypatch, tmp_path)
    # source_text 与 target_text 同约定：视图命令在前，命令行按视图深度缩进
    item = make_item(
        ReviewItemType.unknown_source,
        source_text=[
            "monitor-link group {group-id}",
            "  port {interface-type interface-number} uplink",
        ],
        target_text=[
            "linkage {group-id}",
            "  group {group-id} uplink {interface-type interface-number}",
        ],
        messages=["monitor-link 联动组配置"],
    )

    note = export_decision(
        item,
        source_vendor="huawei",
        source_device_type="switch",
        target_vendor="zte",
        target_device_type="switch",
        accepted_by="tester",
    )

    assert note is None
    path = tmp_path / "supplements" / "huawei" / "switch" / "ext_monitor_link_group.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    entry = SupplementEntry.model_validate(raw)
    assert entry.description == "monitor-link 联动组配置"
    # 占位符名规范化：连字符 → 下划线（加载层只识别 {\\w+}）
    assert entry.source.view_path == ["monitor-link group {group_id}"]
    assert entry.source.command == ["port {interface_type_interface_number} uplink"]
    assert set(entry.source.parameters) == {"group_id", "interface_type_interface_number"}
    assert entry.target.view_path == ["linkage {group_id}"]
    assert entry.target.command == [
        "group {group_id} uplink {interface_type_interface_number}"
    ]


def test_export_failure_returns_note(tmp_path: Path, monkeypatch) -> None:
    set_knowledge_root(monkeypatch, tmp_path)
    # missing_target_impl 缺实体 id：应返回错误说明而非抛异常
    item = make_item(ReviewItemType.missing_target_impl, entities_id=[], target_text=["x"])

    note = export_decision(
        item,
        source_vendor="huawei",
        source_device_type="switch",
        target_vendor="zte",
        target_device_type="switch",
    )

    assert note is not None
    assert "知识库回写失败" in note


def test_remove_accepted_knowledge_deletes_entry_yaml(tmp_path: Path, monkeypatch) -> None:
    set_knowledge_root(monkeypatch, tmp_path)
    item = make_item(
        ReviewItemType.unknown_source,
        source_text=[
            "monitor-link group {group-id}",
            "  port {interface-type interface-number} uplink",
        ],
        target_text=["linkage {group-id}", "  group {group-id} uplink {interface-type interface-number}"],
    )
    path = tmp_path / "supplements" / "huawei" / "switch" / "ext_monitor_link_group.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("id: ext_monitor_link_group\n", encoding="utf-8")

    note = remove_accepted_knowledge(
        item,
        source_vendor="huawei",
        source_device_type="switch",
        target_vendor="zte",
        target_device_type="switch",
    )

    # slug 规则与写入对称：ext 文件被删除
    assert note is None
    assert not path.exists()


def test_remove_accepted_knowledge_reverts_verified(tmp_path: Path, monkeypatch) -> None:
    set_knowledge_root(monkeypatch, tmp_path)
    item = make_item(ReviewItemType.unverified_impl, entities_id=["ospf_process"])
    path = tmp_path / "vendors" / "zte" / "switch" / "ospf_process.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("verified: true\n", encoding="utf-8")

    note = remove_accepted_knowledge(
        item,
        source_vendor="huawei",
        source_device_type="switch",
        target_vendor="zte",
        target_device_type="switch",
    )

    assert note is None
    assert "verified: false" in path.read_text(encoding="utf-8")
