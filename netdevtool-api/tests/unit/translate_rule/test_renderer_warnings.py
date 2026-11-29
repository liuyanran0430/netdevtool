"""invalid_param 告警整段扩展（含视图头行）的行为测试。"""

from unittest.mock import MagicMock

from app.translate_rule.renderer import (
    EntityTarget,
    RenderWarning,
    Renderer,
    TranslationOutput,
)


def make_renderer() -> Renderer:
    registry = MagicMock()
    registry.get_profile.return_value = MagicMock()
    return Renderer(registry, "zte", "switch")


def test_expand_invalid_warning_covers_view_and_sibling_lines() -> None:
    renderer = make_renderer()
    output = TranslationOutput()
    # 视图行 1 + uplink 行 2 由 invalid 实例触发；downlink 行 3 属同实体后处理实例
    output.warnings.append(
        RenderWarning((2,), "参数校验失败: ext_x（缺少参数 downlink_id）", "invalid_param", "error", entity_id="ext_x")
    )
    output.entity_targets["ext_x"] = EntityTarget(
        entity_id="ext_x", source_nos=(2, 1, 3), command_nos=(2, 3)
    )

    renderer._expand_invalid_warnings(output)

    assert output.warnings[0].no == (1, 2, 3)


def test_expand_invalid_warning_keeps_unrelated_warnings() -> None:
    renderer = make_renderer()
    output = TranslationOutput()
    output.warnings.append(
        RenderWarning((5,), "未识别的命令，已原样保留", "unknown_command", "error")
    )
    output.warnings.append(
        RenderWarning((2,), "参数校验失败: ext_x（缺少参数 downlink_id）", "invalid_param", "error", entity_id="ext_x")
    )
    output.entity_targets["ext_x"] = EntityTarget(entity_id="ext_x", source_nos=(1, 2))

    renderer._expand_invalid_warnings(output)

    assert output.warnings[0].no == (5,)
    assert output.warnings[0].entity_id is None
    assert output.warnings[1].no == (1, 2)


def test_expand_invalid_warning_without_entity_target_unchanged() -> None:
    renderer = make_renderer()
    output = TranslationOutput()
    output.warnings.append(
        RenderWarning((2,), "参数校验失败: ext_x（缺少参数）", "invalid_param", "error", entity_id="ext_x")
    )

    renderer._expand_invalid_warnings(output)

    assert output.warnings[0].no == (2,)
