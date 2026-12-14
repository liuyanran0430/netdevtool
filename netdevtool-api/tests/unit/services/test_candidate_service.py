"""生成候选：两步 LLM 输入组装与留痕（mock RAG 与 LLM）。"""

import json
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from langchain_core.prompts import ChatPromptTemplate

from app.llm.chain import StructuredCall
from app.llm.client import LLMUsage
from app.models import CandidateStatus, Device, ReviewItem, ReviewItemType
from app.rag.qa_retriever import QaEvidence, QaRetrievalResult
from app.services import candidate_service
from app.translate_rule.models import EntitySpec


def make_device(vendor: str, vendor_en: str, model: str) -> MagicMock:
    device = MagicMock(spec=Device)
    device.vendor = vendor
    device.vendor_en = vendor_en
    device.model = model
    return device


def make_item(item_type: ReviewItemType) -> MagicMock:
    item = MagicMock(spec=ReviewItem)
    item.id = 11
    item.user_id = 1
    item.item_hash = "hash-1"
    item.type = item_type
    item.src_dev_id = 1
    item.dest_dev_id = 2
    item.source_text = ["ospf 100", "  router-id 1.1.1.1"]
    item.entities_id = ["ospf"]
    return item


def make_evidence() -> QaEvidence:
    return QaEvidence(
        kb_id=1,
        doc_id=1,
        file_name="manual.pdf",
        chunk_index=0,
        point_id="p1",
        score=0.9,
        text="ospf {process_id} 配置命令",
    )


class _FakeCandidate:
    """替身：绕开 SQLAlchemy 实例未持久化无 id 的问题。"""

    def __init__(self, review_item_id: int, status: CandidateStatus) -> None:
        self.id = 88
        self.review_item_id = review_item_id
        self.status = status
        self.request_json: str | None = None
        self.response_json: str | None = None
        from datetime import datetime

        self.created_at = datetime(2026, 11, 28, 10, 0, 0)


@pytest.fixture
def item_repo(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    repo = MagicMock()
    monkeypatch.setattr(
        candidate_service, "ReviewItemRepository", lambda db: repo
    )
    return repo


@pytest.fixture(autouse=True)
def no_llm_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认替身 llm_run，避免单测真实写 ai_runs。"""

    @contextmanager
    def _run(**kwargs):
        yield []

    monkeypatch.setattr(candidate_service, "llm_run", _run)


def test_generate_unknown_source_two_steps(
    db: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    item_repo: MagicMock,
) -> None:
    item_repo.get_by_hash.return_value = make_item(ReviewItemType.unknown_source)
    devices = {1: make_device("华为", "huawei", "S5735"), 2: make_device("中兴", "zte", "X5")}
    db.get.side_effect = lambda model, pk: devices.get(pk)

    def fake_refresh(obj, *args, **kwargs):
        return None

    db.refresh.side_effect = fake_refresh
    db.add.return_value = None

    real_candidate_cls = candidate_service.SupplementCandidate
    monkeypatch.setattr(
        candidate_service,
        "SupplementCandidate",
        lambda **kwargs: _FakeCandidate(
            kwargs["review_item_id"], kwargs["status"]
        ),
    )

    def fake_retrieve(
        session, *, query, mode, vendor, trace_id=None, current_only=False,
        allow_rewrite=True,
    ):
        assert vendor in {"huawei", "zte"}
        return QaRetrievalResult(evidences=[make_evidence()], top_score=0.9)

    monkeypatch.setattr(candidate_service, "retrieve_for_qa", fake_retrieve)

    calls: list[tuple[type, dict]] = []

    def fake_invoke(prompt, variables, schema, **kwargs):
        assert isinstance(prompt, ChatPromptTemplate)
        calls.append((schema, dict(variables)))
        if schema is candidate_service.SourceAnalysis:
            payload = candidate_service.SourceAnalysis(
                description="配置 OSPF 进程与路由器 ID",
                view_path=["ospf {process_id}"],
                command_lines=["router-id {router_id}"],
                notes="在系统视图下执行",
            )
        else:
            payload = candidate_service.TargetDraft(
                target_lines=["ospf {process_id}", "  router-id {router_id}"],
                pre_commands=["system-view"],
                view_path=["system-view"],
                reasoning="依据 [证据1]",
            )
        return StructuredCall(
            payload=payload, usage=LLMUsage(prompt_tokens=1, completion_tokens=1), content="{}"
        )

    monkeypatch.setattr(candidate_service, "invoke_structured", fake_invoke)
    collected: list[object] = []

    @contextmanager
    def fake_llm_run(**kwargs):
        assert kwargs["biz_type"] == "review_candidate"
        assert kwargs["trace_id"] == "hash-1"
        yield collected

    monkeypatch.setattr(candidate_service, "llm_run", fake_llm_run)

    out = candidate_service.generate_candidate(db, user_id=1, item_hash="hash-1")

    # 两步 LLM 的 usage 都计入 ai_runs 收集列表
    assert len(collected) == 2

    # 两步调用：第一步 SourceAnalysis、第二步 TargetDraft
    assert [schema for schema, _ in calls] == [
        candidate_service.SourceAnalysis,
        candidate_service.TargetDraft,
    ]
    assert calls[0][1]["vendor"] == "huawei"
    assert "ospf 100" in calls[0][1]["command"]
    # 第二步输入来自第一步输出
    assert calls[1][1]["description"] == "配置 OSPF 进程与路由器 ID"
    assert "ospf {process_id}" in calls[1][1]["command"]
    assert out.target_lines == ["ospf {process_id}", "  router-id {router_id}"]
    assert out.status == "successed"
    # 生成成功后回写审核条目：source_text 用 view_path + 按视图深度缩进的命令行，
    # target_text 同约定
    written = item_repo.get_by_hash.return_value
    assert written.source_text == ["ospf {process_id}", "  router-id {router_id}"]
    assert written.target_text == [
        "system-view",
        "  ospf {process_id}",
        "    router-id {router_id}",  # 原 2 空格子命令缩进 + 视图深度 2 空格
    ]
    # 第一步功能说明追加进 messages（去重）
    assert written.messages == ["配置 OSPF 进程与路由器 ID"]
    # 留痕写入
    candidate = out.id and None  # noqa: F841
    assert out.id == 88


def test_generate_missing_target_impl_uses_entity_description(
    db: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    item_repo: MagicMock,
) -> None:
    item_repo.get_by_hash.return_value = make_item(ReviewItemType.missing_target_impl)
    devices = {1: make_device("华为", "huawei", "S5735"), 2: make_device("中兴", "zte", "X5")}
    db.get.side_effect = lambda model, pk: devices.get(pk)
    db.refresh.side_effect = lambda obj, *a, **k: None

    monkeypatch.setattr(
        candidate_service,
        "SupplementCandidate",
        lambda **kwargs: _FakeCandidate(kwargs["review_item_id"], kwargs["status"]),
    )
    monkeypatch.setattr(
        candidate_service,
        "retrieve_for_qa",
        lambda session, **kwargs: QaRetrievalResult(
            evidences=[make_evidence()], top_score=0.9
        ),
    )

    registry = MagicMock()
    registry.get_entity.return_value = EntitySpec(
        id="ospf", description="配置 OSPF 进程"
    )
    monkeypatch.setattr(candidate_service, "get_registry", lambda: registry)

    captured: dict = {}

    def fake_invoke(prompt, variables, schema, **kwargs):
        captured["schema"] = schema
        captured["variables"] = dict(variables)
        return StructuredCall(
            payload=candidate_service.TargetDraft(target_lines=["ospf {process_id}"]),
            usage=LLMUsage(prompt_tokens=1, completion_tokens=1),
            content="{}",
        )

    monkeypatch.setattr(candidate_service, "invoke_structured", fake_invoke)

    out = candidate_service.generate_candidate(db, user_id=1, item_hash="hash-1")

    # 复用第二步：只调一次 LLM，功能说明取实体 description，命令段为 source_text
    assert captured["schema"] is candidate_service.TargetDraft
    assert captured["variables"]["description"] == "配置 OSPF 进程"
    assert "ospf 100" in captured["variables"]["command"]
    assert captured["variables"]["vendor"] == "zte"
    assert out.description is None
    assert out.target_lines == ["ospf {process_id}"]
    # 目标侧无实现：source_text 不变，target_text 回写拼接结果（无视图命令则不缩进）
    written = item_repo.get_by_hash.return_value
    assert written.source_text == ["ospf 100", "  router-id 1.1.1.1"]
    assert written.target_text == ["ospf {process_id}"]
    # 实体 description 追加进 messages
    assert written.messages == ["配置 OSPF 进程"]


def test_generate_empty_target_lines_is_business_failure(
    db: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    item_repo: MagicMock,
) -> None:
    """证据不足时模型返回空 target_lines：按业务失败处理，而非结构校验错误。"""
    item_repo.get_by_hash.return_value = make_item(ReviewItemType.missing_target_impl)
    devices = {1: make_device("华为", "huawei", "S5735"), 2: make_device("中兴", "zte", "X5")}
    db.get.side_effect = lambda model, pk: devices.get(pk)
    db.refresh.side_effect = lambda obj, *a, **k: None

    monkeypatch.setattr(
        candidate_service,
        "SupplementCandidate",
        lambda **kwargs: _FakeCandidate(kwargs["review_item_id"], kwargs["status"]),
    )
    monkeypatch.setattr(
        candidate_service,
        "retrieve_for_qa",
        lambda session, **kwargs: QaRetrievalResult(
            evidences=[make_evidence()], top_score=0.9
        ),
    )
    registry = MagicMock()
    registry.get_entity.return_value = EntitySpec(id="ospf", description="配置 OSPF 进程")
    monkeypatch.setattr(candidate_service, "get_registry", lambda: registry)
    monkeypatch.setattr(
        candidate_service,
        "invoke_structured",
        lambda *args, **kwargs: StructuredCall(
            payload=candidate_service.TargetDraft(target_lines=[]),
            usage=LLMUsage(prompt_tokens=1, completion_tokens=1),
            content="{}",
        ),
    )

    with pytest.raises(candidate_service.CandidateGenerationError) as exc_info:
        candidate_service.generate_candidate(db, user_id=1, item_hash="hash-1")

    assert "命令语法" in str(exc_info.value)


def test_generate_query_rewrite_on_zero_recall(
    db: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    item_repo: MagicMock,
) -> None:
    """step2 零召回时触发 LLM 查询改写，改写后再检索一轮。"""
    item_repo.get_by_hash.return_value = make_item(ReviewItemType.missing_target_impl)
    devices = {1: make_device("华为", "huawei", "S5735"), 2: make_device("中兴", "zte", "X5")}
    db.get.side_effect = lambda model, pk: devices.get(pk)
    db.refresh.side_effect = lambda obj, *a, **k: None

    monkeypatch.setattr(
        candidate_service,
        "SupplementCandidate",
        lambda **kwargs: _FakeCandidate(kwargs["review_item_id"], kwargs["status"]),
    )

    retrieve_queries: list[str] = []

    def fake_retrieve(session, *, query, **kwargs):
        retrieve_queries.append(query)
        # 第一次零召回，改写后有结果
        evidences = [] if len(retrieve_queries) == 1 else [make_evidence()]
        return QaRetrievalResult(evidences=evidences, top_score=0.9)

    monkeypatch.setattr(candidate_service, "retrieve_for_qa", fake_retrieve)

    registry = MagicMock()
    registry.get_entity.return_value = EntitySpec(id="ospf", description="配置 OSPF 进程")
    monkeypatch.setattr(candidate_service, "get_registry", lambda: registry)

    calls: list[type] = []

    def fake_invoke(prompt, variables, schema, **kwargs):
        calls.append(schema)
        if schema is candidate_service.RewrittenQuery:
            return StructuredCall(
                payload=candidate_service.RewrittenQuery(query="接口联动 LINKGROUP 配置"),
                usage=LLMUsage(prompt_tokens=1, completion_tokens=1),
                content="{}",
            )
        return StructuredCall(
            payload=candidate_service.TargetDraft(target_lines=["link-group {group-id}"]),
            usage=LLMUsage(prompt_tokens=1, completion_tokens=1),
            content="{}",
        )

    monkeypatch.setattr(candidate_service, "invoke_structured", fake_invoke)

    out = candidate_service.generate_candidate(db, user_id=1, item_hash="hash-1")

    # 改写调用在前，生成调用在后；检索共两轮
    assert calls == [
        candidate_service.RewrittenQuery,
        candidate_service.TargetDraft,
    ]
    assert len(retrieve_queries) == 2
    assert retrieve_queries[0] == "配置 OSPF 进程"
    assert retrieve_queries[1] == "接口联动 LINKGROUP 配置"
    assert out.target_lines == ["link-group {group-id}"]
    assert out.status == "successed"


def test_generate_failed_records_candidate(
    db: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    item_repo: MagicMock,
) -> None:
    item_repo.get_by_hash.return_value = make_item(ReviewItemType.unknown_source)
    devices = {1: make_device("华为", "huawei", "S5735"), 2: make_device("中兴", "zte", "X5")}
    db.get.side_effect = lambda model, pk: devices.get(pk)
    db.refresh.side_effect = lambda obj, *a, **k: None

    candidates: list[_FakeCandidate] = []

    def make_candidate(**kwargs):
        obj = _FakeCandidate(kwargs["review_item_id"], kwargs["status"])
        candidates.append(obj)
        return obj

    monkeypatch.setattr(candidate_service, "SupplementCandidate", make_candidate)
    monkeypatch.setattr(
        candidate_service,
        "retrieve_for_qa",
        lambda session, **kwargs: QaRetrievalResult(evidences=[], top_score=0.0),
    )

    with pytest.raises(candidate_service.CandidateGenerationError):
        candidate_service.generate_candidate(db, user_id=1, item_hash="hash-1")

    # 检索无证据：候选标记失败并留痕错误信息与已收集的检索输入
    assert candidates[0].status == CandidateStatus.failed
    assert "未检索到" in json.loads(candidates[0].response_json)["error"]
    assert "step1_query" in json.loads(candidates[0].request_json)
