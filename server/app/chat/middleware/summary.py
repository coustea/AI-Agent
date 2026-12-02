"""官方滚动摘要装配；单次物理摘要请求自带重试、观测与协议校验。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any
from uuid import uuid4

from deepagents.middleware.summarization import (
    SUMMARIZATION_EVENT_KEY,
    SummarizationMiddleware,
)
from langchain.agents.middleware import AgentMiddleware, wrap_model_call
from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest, ModelResponse
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, get_buffer_string
from langchain_core.runnables import RunnableLambda

from app.chat.messages import extract_message_text
from app.chat.middleware.tokens import TokenMiddleware, count_context_tokens
from app.chat.model import RETRY_ERRORS, ModelProtocolError, validate_model_response
from app.chat.prompt import load_prompt
from app.chat.workspace import WorkspaceBackend
from app.config import AppSettings


def get_context_budget(cfg: AppSettings) -> int:
    """计算 Tutor、Explorer、Worker 共用的实际输入预算。

    上下文窗口和历史预算属于 Agent Harness；最大输出 Token 属于 LLM。
    先按 safety_ratio 预留空间，再扣除最大输出，最后限制在 working_tokens 内。
    """
    context = cfg.agent.context
    input_capacity = (
        int(context.context_window * (1 - context.safety_ratio))
        - cfg.agent.llm.max_output_tokens
    )
    budget = min(context.working_tokens, input_capacity)
    if budget <= 0:
        raise ValueError(
            "模型输入预算无效：请检查 agent.context.context_window、"
            "agent.context.working_tokens、agent.context.safety_ratio "
            "和 agent.llm.max_output_tokens"
        )
    return budget


def effective_messages(state: dict[str, Any]) -> list[BaseMessage]:
    """按官方摘要事件投影当前有效上下文，不按消息数量猜测覆盖范围。"""
    return SummarizationMiddleware._apply_event_to_messages(
        list(state.get("messages") or []),
        state.get(SUMMARIZATION_EVENT_KEY),
    )


class BudgetedSummary(SummarizationMiddleware):
    """使用 Harness 配置的硬上限执行官方压缩后的溢出检查。"""

    def __init__(self, *, budget: int, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.budget = budget

    def _input_budget(self, request: ModelRequest) -> int:
        """返回配置中的输入预算，兼容没有模型 profile 的本地供应商。"""
        return self.budget


def build_summary_middleware(
    model: BaseChatModel,
    *,
    name: str,
    backend: WorkspaceBackend,
    cfg: AppSettings,
) -> AgentMiddleware:
    """装配官方摘要；预算统一从配置计算，不由 Agent 重复传参。"""
    budget = get_context_budget(cfg)
    summary_prompt = load_prompt("middleware/summary", variables=("messages",)).body
    metrics = TokenMiddleware(name + "_summary")

    async def invoke_summary_once(messages: Sequence[BaseMessage]) -> str:
        """发起一次物理摘要请求，并在本次尝试内完成观测与协议校验。"""
        rendered = get_buffer_string(messages)
        prompt = HumanMessage(content=summary_prompt.format(messages=rendered))
        call_id = uuid4().hex
        metrics.record_context([prompt], call_id=call_id)

        try:
            response = await model.ainvoke(
                [prompt],
                config={"metadata": {"model_call_id": call_id}},
            )
        except Exception as exc:
            metrics.record_usage(getattr(exc, "usage_metadata", None), call_id=call_id)
            raise

        if isinstance(response, AIMessage):
            metrics.record_usage(response.usage_metadata, call_id=call_id)
            validate_model_response(response)

        text = extract_message_text(response.content).strip()
        if not text:
            raise ModelProtocolError("摘要模型未返回有效摘要")
        return text

    summary_runner = RunnableLambda(invoke_summary_once).with_retry(
        retry_if_exception_type=RETRY_ERRORS,
        stop_after_attempt=cfg.agent.execution.model_retries + 1,
    )

    @wrap_model_call(
        state_schema=SummarizationMiddleware.state_schema,
        name="WorkingSummarizationMiddleware",
    )
    async def summarize(
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """按当前请求的固定开销动态设置保留量，避免并发请求共享可变策略。"""
        fixed_tokens = count_context_tokens(
            [],
            system_message=request.system_message,
            tools=request.tools,
        )
        available_history = budget - fixed_tokens
        if available_history <= 0:
            raise ContextOverflowError(
                "System Prompt 与工具定义已超过 Agent 输入预算，无法通过历史摘要解决"
            )

        keep_tokens = max(
            1,
            int(available_history * cfg.agent.context.summary_target_ratio),
        )
        middleware = BudgetedSummary(
            model=model,
            backend=backend,
            budget=budget,
            trigger=(
                "tokens",
                max(1, int(budget * cfg.agent.context.summary_trigger_ratio)),
            ),
            keep=("tokens", keep_tokens),
            token_counter=count_context_tokens,
            trim_tokens_to_summarize=None,
            summarizer=summary_runner.ainvoke,
        )
        return await middleware.awrap_model_call(request, handler)

    return summarize
