"""查询改写：结构化改写成功、LLM 失败降级与无差异不返回。"""

from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from app.llm.client import LLMError
from app.rag import qa_rewrite
from app.rag.qa_rewrite import RewrittenQuery, rewrite_retrieval_query


def patch_llm(
    monkeypatch: pytest.MonkeyPatch,
    *,
    payload: RewrittenQuery | None = None,
    error: Exception | None = None,
) -> Mock:
    """替换 LLM 调用与计量上下文，返回 invoke_structured 的 mock。"""
    run_cm = MagicMock()
    run_cm.__enter__.return_value = MagicMock()
    monkeypatch.setattr(qa_rewrite, "llm_run", Mock(return_value=run_cm))
    invoke = Mock()
    if error is not None:
        invoke.side_effect = error
    else:
        invoke.return_value = SimpleNamespace(payload=payload, usage=Mock())
    monkeypatch.setattr(qa_rewrite, "invoke_structured", invoke)
    return invoke


def test_rewrite_returns_rewritten_query(monkeypatch: pytest.MonkeyPatch) -> None:
    invoke = patch_llm(
        monkeypatch,
        payload=RewrittenQuery(rewritten_query="OSPF 邻居建立 排查 命令"),
    )

    result = rewrite_retrieval_query(
        "路由器邻居起不来", scenario="fallback", vendor="huawei", trace_id="t1"
    )

    assert result == "OSPF 邻居建立 排查 命令"
    assert invoke.call_args.kwargs["timeout"] == 10.0


def test_rewrite_uses_troubleshoot_prompt_for_scenario(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invoke = patch_llm(
        monkeypatch, payload=RewrittenQuery(rewritten_query="端口 DOWN 排查")
    )

    result = rewrite_retrieval_query(
        "交换机端口插上没反应", scenario="troubleshoot", vendor="h3c"
    )

    assert result == "端口 DOWN 排查"
    system_template = invoke.call_args.args[0].messages[0].prompt.template  # type: ignore[attr-defined]
    assert "故障" in system_template


def test_rewrite_llm_failure_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_llm(monkeypatch, error=LLMError("timeout"))

    result = rewrite_retrieval_query("接口配置", scenario="fallback")

    assert result is None


def test_rewrite_without_change_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_llm(monkeypatch, payload=RewrittenQuery(rewritten_query="OSPF 邻居失败"))

    result = rewrite_retrieval_query("OSPF 邻居失败", scenario="fallback")

    assert result is None


def test_rewrite_unknown_scenario_skips_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    invoke = patch_llm(monkeypatch, payload=RewrittenQuery(rewritten_query="x"))

    result = rewrite_retrieval_query("任意查询", scenario="invalid")

    assert result is None
    invoke.assert_not_called()
