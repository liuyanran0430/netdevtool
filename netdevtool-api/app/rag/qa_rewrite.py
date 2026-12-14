"""查询改写：CRAG 式降级重查与故障排查前置改写共用的轻量 LLM 改写能力。

两种场景共用同一入口 `rewrite_retrieval_query`：
- fallback：检索结果不足时，把口语化查询改写为术语化查询再重查一轮；
- troubleshoot：故障排查意图在首轮检索前，主动把口语化故障描述改写为
  「故障现象 + 设备型号 + 命令关键词」组合。

改写失败、超时或改写前后无差异时返回 None，调用方静默降级用原查询。
"""

from __future__ import annotations

from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel, Field

from app.config import settings
from app.llm.chain import invoke_structured
from app.llm.client import LLMError
from app.services.ai_billing import llm_run

_REWRITE_TIMEOUT = 10.0
_REWRITE_MAX_CHARS = 200


class RewrittenQuery(BaseModel):
    """查询改写结果。"""

    rewritten_query: str = Field(description="改写后的检索查询")
    reason: str = Field(default="", description="一句话说明改写思路（中文）")


_FALLBACK_SYSTEM_PROMPT = """你是网络运维知识库检索查询改写器，只输出 JSON。

用户刚进行的检索效果不佳（证据不足或得分过低）。请把用户的查询改写为
更适合知识库检索的形式：
1. 把口语化表达替换为设备手册中的专业术语（如「起不来」→「端口 DOWN / 接口故障」）；
2. 保留查询中的设备型号、厂商、命令关键字等实体，不要丢失或泛化；
3. 不要扩展成句子，输出检索关键词组合，长度不超过 50 字；
4. 若原查询已经是术语化表达、没有改写空间，rewritten_query 原样返回并说明原因。

输出 JSON 字段：rewritten_query、reason。"""

_TROUBLESHOOT_SYSTEM_PROMPT = """你是网络运维故障排查检索查询改写器，只输出 JSON。

用户用口语描述了故障现象，需要改写为「故障现象术语 + 设备型号 + 命令关键词」
的组合，便于在故障案例知识库中检索：
1. 把口语化故障描述映射为手册术语（如「网很慢」→「转发性能下降 丢包」）；
2. 必须保留用户提到的设备型号、厂商、接口/协议名等实体；
3. 输出检索关键词组合，不要写成完整句子，长度不超过 50 字；
4. 信息不足时尽量按已知实体改写，不要编造型号。

输出 JSON 字段：rewritten_query、reason。"""

_SCENARIO_PROMPTS = {
    "fallback": _FALLBACK_SYSTEM_PROMPT,
    "troubleshoot": _TROUBLESHOOT_SYSTEM_PROMPT,
}


def rewrite_retrieval_query(
    query: str,
    *,
    scenario: str = "fallback",
    vendor: str | None = None,
    trace_id: str | None = None,
) -> str | None:
    """改写检索查询；失败或无差异时返回 None，调用方用原查询降级。"""
    system_prompt = _SCENARIO_PROMPTS.get(scenario)
    if system_prompt is None:
        return None
    try:
        with llm_run(biz_type="chat_query_rewrite", trace_id=trace_id) as usages:
            call = invoke_structured(
                ChatPromptTemplate.from_messages(
                    [
                        ("system", system_prompt),
                        (
                            "human",
                            "厂商上下文：{vendor}\n原始查询：{query}",
                        ),
                    ]
                ),
                {"vendor": vendor or "all", "query": query},
                RewrittenQuery,
                temperature=0.0,
                timeout=_REWRITE_TIMEOUT,
                max_tokens=256,
                model_name=settings.CHAT_INTENT_MODEL
                or settings.CHAT_QA_MODEL
                or None,
            )
            usages.append(call.usage)
    except LLMError:
        return None
    rewritten = call.payload.rewritten_query.strip()
    if not rewritten or rewritten == query.strip():
        return None
    return rewritten[:_REWRITE_MAX_CHARS]
