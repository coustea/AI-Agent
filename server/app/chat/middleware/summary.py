"""官方滚动摘要装配；单次物理摘要请求自带重试、观测与协议校验。"""

from __future__ import annotations

from collections.abc import Sequence
from contextvars import ContextVar
from typing import Any
from uuid import uuid4

from deepagents.middleware.summarization import (
    SUMMARIZATION_EVENT_KEY,
    SummarizationMiddleware,
)
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, get_buffer_string
from langchain_core.runnables import RunnableLambda

from app.chat.messages import extract_message_text
from app.chat.middleware.tokens import TokenMiddleware, count_context_tokens
from app.chat.model import RETRY_ERRORS, ModelProtocolError, validate_model_response
from app.chat.prompt import load_prompt
from app.chat.workspace import WorkspaceBackend
from app.config import AppSettings


def get_context_budget(cfg: AppSettings, *, explorer: bool = False) -> tuple[int, int]:
    """按角色计算工作输入预算与输出上限；Tutor 和 Worker 完全一致。"""
    llm = cfg.agent.llm
    context = cfg.agent.context
    output_budget = llm.max_output_tokens
    working_tokens = context.working_tokens
    if explorer:
        output_budget = min(output_budget, context.explorer_max_output_tokens)
        working_tokens = min(working_tokens, context.explorer_working_tokens)

    input_budget = min(working_tokens, int(llm.context_window * 0.95) - output_budget)
    if input_budget <= 0 or output_budget <= 0:
        raise ValueError("模型输入或输出预算无效：请检查 context_window、working_tokens 和输出上限")
    return input_budget, output_budget


def effective_messages(state: dict[str, Any]) -> list[BaseMessage]:
    """按官方摘要事件投影当前有效上下文，不按消息数量猜测覆盖范围。

    Args:
        state: 当前图状态，含原始消息与官方摘要事件。

    Returns:
        模型实际可见的有效消息序列。
    """
    return SummarizationMiddleware._apply_event_to_messages(
        list(state.get("messages") or []), state.get(SUMMARIZATION_EVENT_KEY),
    )


# 当前请求的固定开销（System Prompt + 工具 Schema），并发子代理之间互不影响。
_FIXED_TOKENS: ContextVar[int | None] = ContextVar("summary_fixed_tokens", default=None)


class WorkingSummarizationMiddleware(SummarizationMiddleware):
    """把官方摘要限制在动态工作预算内，其余行为全部沿用官方实现。"""

    def __init__(self, *args: object, working_budget: int, keep_ratio: float, **kwargs: object) -> None:
        """记录当前角色的有效输入预算与摘要后目标占用比例。"""
        super().__init__(*args, **kwargs)
        self.working_budget = working_budget
        self.keep_ratio = keep_ratio

    def _input_budget(self, request: ModelRequest) -> int:
        """取官方容量与工作预算的较小值；无容量信息时直接使用工作预算。"""
        capacity = super()._input_budget(request)
        return min(capacity, self.working_budget) if capacity is not None else self.working_budget

    def _determine_cutoff_index(self, messages: list[Any]) -> int:
        """按本次请求扣除固定开销后的剩余空间决定保留范围。

        固定 Prompt 与工具 Schema 无法压缩，不能把它们算进摘要后的历史预算，
        否则摘要完成仍会超预算并直接失败。
        """
        fixed = _FIXED_TOKENS.get()
        if fixed is None:
            return super()._determine_cutoff_index(messages)
        # 比例作用于可压缩空间：固定 Prompt 与工具 Schema 已经占用的部分不能再算进来，
        # 否则摘要后仍会超预算。
        keep = max(1, int(max(0, self.working_budget - fixed) * self.keep_ratio))
        # 官方实现把保留策略保存在内部 helper 上。
        self._lc_helper.keep = ("tokens", keep)
        return super()._determine_cutoff_index(messages)

    async def awrap_model_call(self, request: ModelRequest, handler: Any) -> ModelResponse:
        """测量本次请求的固定开销，供摘要保留范围计算使用。"""
        token = _FIXED_TOKENS.set(count_context_tokens(
            [], system_message=request.system_message, tools=request.tools,
        ))
        try:
            return await super().awrap_model_call(request, handler)
        finally:
            _FIXED_TOKENS.reset(token)


def build_summary_middleware(
    model: BaseChatModel, *, name: str, backend: WorkspaceBackend,
    cfg: AppSettings, budget: int,
) -> SummarizationMiddleware:
    """装配官方摘要；摘要仅是一次带重试、观测与输出预算的模型调用。

    Args:
        model: 三个智能体共享的非思考模型客户端，不在实例上保存本轮状态。
        name: 当前角色名，用于区分主调用与摘要调用的统计标签。
        backend: 本轮工作区，用于官方历史归档及超大工具输出转存。
        cfg: 模型重试、摘要触发比例与摘要输出上限。
        budget: 当前角色预留输出空间后的实际输入上限。

    Returns:
        使用官方摘要边界与溢出恢复能力的中间件。
    """
    summary_prompt = load_prompt("middleware/summary", variables=("messages",)).body
    output_tokens = min(cfg.agent.context.summary_max_output_tokens, cfg.agent.llm.max_output_tokens)
    metrics = TokenMiddleware(name + "_summary")

    async def invoke_summary_once(messages: Sequence[BaseMessage]) -> str:
        """发起一次物理摘要请求，并在本次尝试内完成观测与协议校验。"""
        rendered = get_buffer_string(messages)
        prompt = HumanMessage(content=summary_prompt.format(messages=rendered))
        # 每次物理尝试使用独立 call_id，重试不再共享同一个统计标识。
        call_id = uuid4().hex
        metrics.record_context([prompt], call_id=call_id)
        try:
            response = await model.ainvoke(
                [prompt],
                config={"metadata": {"model_call_id": call_id}},
                max_tokens=output_tokens,
            )
        except Exception as exc:
            metrics.record_usage(getattr(exc, "usage_metadata", None), call_id=call_id)
            raise
        if isinstance(response, AIMessage):
            # 已产生的实际 usage 即使响应被截断也应记录。
            metrics.record_usage(response.usage_metadata, call_id=call_id)
            validate_model_response(response)
        text = extract_message_text(response.content).strip()
        if not text:
            raise ModelProtocolError("摘要模型未返回有效摘要")
        return text

    # 只重试明确可恢复的模型异常；截断与协议错误必须原样抛出，不能重放原请求。
    summary_runner = RunnableLambda(invoke_summary_once).with_retry(
        retry_if_exception_type=RETRY_ERRORS,
        stop_after_attempt=cfg.agent.execution.model_retries + 1,
    )

    return WorkingSummarizationMiddleware(
        working_budget=budget, keep_ratio=cfg.agent.context.summary_target_ratio,
        model=model, backend=backend,
        trigger=("tokens", int(budget * cfg.agent.context.summary_trigger_ratio)),
        keep=("tokens", int(budget * cfg.agent.context.summary_target_ratio)),
        token_counter=count_context_tokens,
        trim_tokens_to_summarize=None,
        summarizer=summary_runner.ainvoke,
    )
