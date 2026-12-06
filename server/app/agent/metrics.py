"""上报模型请求估值及供应商实际用量，不参与消息准备。"""

from collections.abc import Iterable, Sequence
from contextvars import ContextVar
from typing import Any
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage
from langchain_core.messages.utils import MessageLikeRepresentation
from langchain_core.outputs import ChatGeneration, LLMResult
from langchain_core.tools import BaseTool
from langgraph.config import get_config, get_stream_writer
from loguru import logger

from app.agent.tokens import estimate_context
from app.logger import CURRENT_CALL_ID, error_reason, log_exception

FINAL_INPUT_ESTIMATE: ContextVar[tuple[dict[str, int], dict[str, int]] | None] = ContextVar("final_input_estimate", default=None)


class AuxiliaryModelTokens(BaseCallbackHandler):
    """记录文档规划和视觉调用的原生模型事件，支持在 Agent Graph 外使用。"""

    def __init__(self, name: str) -> None:
        """保存日志中的模型用途标签。"""
        self.name = name

    def on_chat_model_start(
        self, serialized: dict[str, Any], messages: list[list[BaseMessage]], *,
        run_id: UUID, **kwargs: Any,
    ) -> None:
        """按本次物理请求实际绑定的工具和输入消息记录分类估算。"""
        tools = kwargs.get("invocation_params", {}).get("tools", ())
        for batch in messages:
            details: dict[str, int] = {}
            breakdown = estimate_context(batch, tools=tools, details=details)
            logger.bind(agent=self.name, call_id=str(run_id), parent_call_id=CURRENT_CALL_ID.get()).debug(
                "模型输入估算 tokens={} breakdown={} subsets={}", sum(breakdown.values()), breakdown, details,
            )

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        """仅记录供应商实际返回的输入输出计数。"""
        for batch in response.generations:
            for generation in batch:
                if isinstance(generation, ChatGeneration) and isinstance(generation.message, AIMessage):
                    usage = generation.message.usage_metadata
                    if usage:
                        logger.bind(agent=self.name, call_id=str(run_id), parent_call_id=CURRENT_CALL_ID.get()).info(
                            "模型实际 usage input={} output={}", usage.get("input_tokens"), usage.get("output_tokens"),
                        )

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        """记录图外辅助模型的物理请求错误，避免重试或回退隐藏原始异常。"""
        log_exception(
            error, "辅助模型请求失败；原因：{}", error_reason(error), level="WARNING",
            agent=self.name, call_id=str(run_id), parent_call_id=CURRENT_CALL_ID.get(),
        )


def emit_context_metrics(
    agent_name: str,
    breakdown: dict[str, int],
    *,
    call_id: str,
    details: dict[str, int],
    attempt: int | None = None,
) -> None:
    """只上报已定稿的请求估值，禁止观测层重新计算消息。"""
    logger.bind(agent=agent_name, call_id=call_id).debug(
        "模型输入估算 tokens={} breakdown={} subsets={}",
        sum(breakdown.values()),
        breakdown,
        details,
    )
    metadata = get_config().get("metadata", {})
    payload: dict[str, Any] = {
        "type": "context",
        "agent": agent_name,
        "call_id": call_id,
        "parent_call_id": metadata.get("lc_subagent_tool_call_id"),
        "attempt": attempt if attempt is not None else metadata.get("model_attempt"),
        "estimated": True,
        "context_tokens": sum(breakdown.values()),
        "context_breakdown": breakdown,
    }
    if details:
        # 附件文本是子项，已包含在所属消息分类中，不重复计入总量。
        payload["context_subsets"] = details
    get_stream_writer()(payload)


def emit_usage_metrics(
    agent_name: str,
    usage: dict[str, Any] | None,
    *,
    call_id: str,
) -> None:
    """原样上报供应商真实 usage；没有 usage 时不伪造实际消耗。"""
    if usage is None:
        return
    logger.bind(agent=agent_name, call_id=call_id).info(
        "模型实际 usage input={} output={}",
        usage.get("input_tokens"),
        usage.get("output_tokens"),
    )
    get_stream_writer()({
        "type": "usage",
        "agent": agent_name,
        "call_id": call_id,
        "usage": dict(usage),
    })
