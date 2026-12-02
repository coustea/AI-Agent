"""基于 DeepAgents 官方 SummarizationMiddleware 的滚动摘要装配。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any
from uuid import uuid4

from deepagents.middleware.summarization import SUMMARIZATION_EVENT_KEY, SummarizationMiddleware
from langchain.agents.middleware import AgentMiddleware, wrap_model_call
from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest, ModelResponse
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
    """计算 Tutor、Explorer、Worker 共用的输入预算。"""
    context = cfg.agent.context
    available = (
        int(context.context_window * (1 - context.safety_ratio))
        - cfg.agent.llm.max_output_tokens
    )
    budget = min(context.working_tokens, available)
    if budget <= 0:
        raise ValueError(
            "模型输入预算无效，请检查 context_window、working_tokens、"
            "safety_ratio 和 max_output_tokens"
        )
    return budget


def effective_messages(state: dict[str, Any]) -> list[BaseMessage]:
    """按 DeepAgents 摘要事件还原模型当前实际可见的消息序列。"""
    return SummarizationMiddleware._apply_event_to_messages(
        list(state.get("messages") or []),
        state.get(SUMMARIZATION_EVENT_KEY),
    )


class BudgetedSummary(SummarizationMiddleware):
    """使用当前请求扣除固定开销后的历史预算，其他行为沿用官方实现。"""

    def __init__(self, *, history_budget: int, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.history_budget = history_budget

    def _input_budget(self, request: ModelRequest) -> int:
        # 本地 OpenAI 兼容模型可能没有 model profile，不能依赖框架推断窗口。
        return self.history_budget


def build_summary_middleware(
    model: BaseChatModel,
    *,
    name: str,
    backend: WorkspaceBackend,
    cfg: AppSettings,
) -> AgentMiddleware:
    """装配官方摘要；只为项目特有的预算、重试和 usage 观测增加薄封装。"""
    budget = get_context_budget(cfg)
    context_cfg = cfg.agent.context
    summary_prompt = load_prompt("middleware/summary", variables=("messages",)).body
    metrics = TokenMiddleware(f"{name}_summary")

    async def invoke_summary_once(messages: Sequence[BaseMessage]) -> str:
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

        if not isinstance(response, AIMessage):
            raise ModelProtocolError("摘要模型返回了非 AIMessage 响应")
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
        # System Prompt 和工具 Schema 不会被摘要压缩，必须先从输入预算扣除。
        fixed_tokens = count_context_tokens(
            [],
            system_message=request.system_message,
            tools=request.tools,
        )
        history_budget = budget - fixed_tokens
        if history_budget <= 0:
            raise ValueError(
                f"System Prompt 与工具定义已超过输入预算：fixed={fixed_tokens}, budget={budget}"
            )

        trigger = max(1, int(history_budget * context_cfg.summary_trigger_ratio))
        keep = max(1, int(history_budget * context_cfg.summary_target_ratio))
        middleware = BudgetedSummary(
            history_budget=history_budget,
            model=model,
            backend=backend,
            trigger=("tokens", trigger),
            keep=("tokens", keep),
            token_counter=count_context_tokens,
            trim_tokens_to_summarize=None,
            summarizer=summary_runner.ainvoke,
        )
        return await middleware.awrap_model_call(request, handler)

    return summarize
