"""官方滚动摘要装配；思考模式、重试与预算均由配置决定。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any
from uuid import UUID, uuid4
import time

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
from loguru import logger

from app.chat.messages import extract_message_text
from app.chat.middleware.tokens import (
    count_context_tokens,
    emit_context_metrics,
    emit_usage_metrics,
)
from app.chat.model import (
    RETRY_ERRORS,
    ModelProtocolError,
    configure_model_thinking,
    validate_model_response,
)
from app.chat.prompt import load_prompt
from app.chat.workspace import WorkspaceBackend
from app.config import AppSettings
from app.logger import error_reason, log_exception


def effective_messages(state: dict[str, Any]) -> list[BaseMessage]:
    """按官方摘要事件投影当前有效上下文，不按消息数量猜测覆盖范围。"""
    return SummarizationMiddleware._apply_event_to_messages(
        list(state.get("messages") or []),
        state.get(SUMMARIZATION_EVENT_KEY),
    )


class BudgetedSummary(SummarizationMiddleware):
    """使用 Harness 配置的硬上限执行官方压缩后的溢出检查。"""

    def __init__(self, *, budget: int, **kwargs: Any) -> None:
        """保存 Harness 输入预算，避免依赖外部模型 profile。"""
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
    """按配置装配官方摘要的输入预算与独立思考模式。"""
    budget = cfg.agent.input_budget
    summary_model = configure_model_thinking(
        model,
        cfg,
        enable_thinking=cfg.agent.llm.summary_enable_thinking,
    )
    summary_prompt = load_prompt("middleware/summary", variables=("messages",)).body
    summary_agent = f"{name}_summary"
    trigger = (
        "tokens",
        max(1, int(budget * cfg.agent.context.summary_trigger_ratio)),
    )

    async def invoke_summary_once(messages: Sequence[BaseMessage]) -> str:
        """发起一次物理摘要请求，并在本次尝试内完成观测与协议校验。"""
        rendered = get_buffer_string(messages)
        prompt = HumanMessage(content=summary_prompt.format(messages=rendered))
        call_id = str(uuid4())
        started = time.monotonic()
        call_log = logger.bind(agent=summary_agent, call_id=call_id)
        call_log.info("摘要请求开始 model={} thinking={}", cfg.agent.llm.model, cfg.agent.llm.summary_enable_thinking)
        emit_context_metrics(summary_agent, [prompt], call_id=call_id)

        try:
            response = await summary_model.ainvoke(
                [prompt],
                config={"run_id": UUID(call_id), "metadata": {"model_call_id": call_id}},
            )
            if isinstance(response, AIMessage):
                emit_usage_metrics(summary_agent, response.usage_metadata, call_id=call_id)
                validate_model_response(response)
            text = extract_message_text(response.content).strip()
            if not text:
                raise ModelProtocolError("摘要模型未返回有效摘要")
        except Exception as exc:
            emit_usage_metrics(
                summary_agent,
                getattr(exc, "usage_metadata", None),
                call_id=call_id,
            )
            log_exception(
                exc, "摘要尝试失败 elapsed_ms={}；原因：{}",
                int((time.monotonic() - started) * 1000), error_reason(exc),
                level="WARNING", agent=summary_agent, call_id=call_id,
            )
            raise
        call_log.info("摘要请求完成 elapsed_ms={} output_chars={}", int((time.monotonic() - started) * 1000), len(text))
        return text

    summary_runner = RunnableLambda(invoke_summary_once).with_retry(
        retry_if_exception_type=RETRY_ERRORS,
        stop_after_attempt=cfg.agent.execution.model_retries + 1,
    )

    cached_keep: int | None = None
    cached_middleware: BudgetedSummary | None = None

    @wrap_model_call(
        state_schema=SummarizationMiddleware.state_schema,
        name="WorkingSummarizationMiddleware",
    )
    async def summarize(
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """按当前请求固定开销动态计算保留量，并在预算不变时复用摘要实例。"""
        nonlocal cached_keep, cached_middleware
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
        if cached_middleware is None or keep_tokens != cached_keep:
            cached_keep = keep_tokens
            cached_middleware = BudgetedSummary(
                model=summary_model,
                backend=backend,
                budget=budget,
                trigger=trigger,
                keep=("tokens", keep_tokens),
                token_counter=count_context_tokens,
                trim_tokens_to_summarize=None,
                summarizer=summary_runner.ainvoke,
            )
        return await cached_middleware.awrap_model_call(request, handler)

    return summarize
