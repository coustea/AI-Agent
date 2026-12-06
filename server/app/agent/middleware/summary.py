"""官方滚动摘要装配；固定关闭思考，重试与预算由配置决定。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any
from uuid import uuid4

from deepagents.backends import CompositeBackend
from deepagents.middleware.summarization import (
    SUMMARIZATION_EVENT_KEY,
    SummarizationEvent,
    SummarizationMiddleware,
)
from langchain.agents.middleware import AgentMiddleware, wrap_model_call
from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest, ModelResponse
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableLambda

from app.agent.messages import (
    attachment_reference,
    extract_message_text,
    preview_args,
    redact_data_url,
    reference_images,
)
from app.agent.tokens import count_context_tokens, estimate_context, replace_message, reconcile_message
from app.agent.metrics import emit_context_metrics, emit_usage_metrics
from app.agent.model import (
    ModelProtocolError,
    RETRY_ERRORS,
    configure_model_thinking,
    validate_model_response,
)
from app.agent.prompt import load_prompt
from app.config import AppSettings
from app.logger import error_reason, log_exception


def effective_messages(original: list[BaseMessage], event: SummarizationEvent | None) -> list[BaseMessage]:
    """将图状态中的摘要事件应用于当前消息序列。"""
    if event is None:
        return original
    projected = SummarizationMiddleware._apply_event_to_messages(original, event)
    by_id = {message.id: message for message in original if message.id}
    return [reconcile_message(message, by_id.get(message.id)) for message in projected]


class BudgetedSummary(SummarizationMiddleware):
    """使用 Harness 配置的硬上限执行官方压缩后的溢出检查。"""

    def __init__(self, *, budget: int, **kwargs: Any) -> None:
        """保存 Harness 输入预算，避免依赖外部模型 profile。"""
        super().__init__(**kwargs)
        self.budget = budget
        self.attachment_refs: list[dict[str, Any]] = []

    def _get_effective_messages(self, request: ModelRequest) -> list[BaseMessage]:
        """恢复官方摘要投影并使框架修改过的消息成本失效。"""
        return effective_messages(request.messages, request.state.get(SUMMARIZATION_EVENT_KEY))

    def _input_budget(self, request: ModelRequest) -> int:
        """返回配置中的输入预算，兼容没有模型 profile 的本地供应商。"""
        return self.budget

    def _create_summary(self, messages_to_summarize: list[BaseMessage]) -> str:
        """在官方摘要调用前收集附件索引，供摘要消息保留结构化引用。"""
        self.attachment_refs = _collect_attachment_refs(messages_to_summarize)[-12:]
        return super()._create_summary(messages_to_summarize)

    async def _acreate_summary(self, messages_to_summarize: list[BaseMessage]) -> str:
        """在官方异步摘要调用前收集最近附件索引。"""
        self.attachment_refs = _collect_attachment_refs(messages_to_summarize)[-12:]
        return await super()._acreate_summary(messages_to_summarize)

    def _build_new_messages_with_path(
        self, summary: str, file_path: str | None,
    ) -> list[BaseMessage]:
        """保留官方摘要标记和归档入口，并追加可跨次摘要复用的附件引用。"""
        messages = super()._build_new_messages_with_path(summary, file_path)
        message = messages[0]
        content = [{"type": "text", "text": message.content}]
        content.extend(
            {"type": "text", "text": attachment_reference(ref), "extras": ref}
            for ref in self.attachment_refs
        )
        return [replace_message(message, content=content)]


def _collect_attachment_refs(messages: Sequence[BaseMessage]) -> list[dict[str, Any]]:
    """从附件块和此前摘要索引中按最近出现顺序收集去重引用。"""
    refs: dict[str, dict[str, Any]] = {}
    for message in messages:
        if isinstance(message.content, str):
            continue
        for block in message.content:
            if not isinstance(block, dict):
                continue
            ref = block.get("extras", {})
            if ref.get("stored"):
                key = ref.get("attachment_id") or ref["stored"]
                refs.pop(key, None)
                refs[key] = ref
    return list(refs.values())


def _render_messages_for_summary(messages: Sequence[BaseMessage]) -> str:
    """渲染待摘要正文及工具配对语义，剥离内联 Base64。"""
    lines: list[str] = []
    for message in messages:
        role = message.type.upper()
        parts: list[str] = []
        text = redact_data_url(extract_message_text(reference_images(message.content))).strip()
        if text:
            parts.append(text)
        if isinstance(message, AIMessage) and message.tool_calls:
            calls = ", ".join(
                f"{call.get('name', '?')}({preview_args(str(call.get('name', '')), call.get('args', {}))})"
                for call in message.tool_calls
            )
            parts.append(f"[工具调用] {calls}")
        if isinstance(message, ToolMessage):
            tool_name = message.name or "tool"
            parts.append(f"[工具结果 name={tool_name} id={message.tool_call_id}]")
        body = "\n".join(part for part in parts if part) or "（空消息）"
        lines.append(f"{role}: {body}")
    return "\n\n".join(lines)


def build_summary_middleware(
    model: BaseChatModel,
    *,
    name: str,
    backend: CompositeBackend,
    cfg: AppSettings,
) -> AgentMiddleware:
    """按配置装配官方摘要的输入预算，并固定关闭摘要思考。"""
    budget = cfg.agent.input_budget
    summary_model = configure_model_thinking(
        model,
        cfg,
        enable_thinking=False,
    )
    summary_prompt = load_prompt("middleware/summary", variables=("messages",)).body
    summary_agent = f"{name}_summary"
    trigger = (
        "tokens",
        max(1, int(budget * cfg.agent.context.summary_trigger_ratio)),
    )

    async def invoke_summary_once(prompt: HumanMessage) -> str:
        """发起一次物理摘要请求，只发送文本及附件路径。"""
        run_id = uuid4()
        call_id = str(run_id)
        details: dict[str, int] = {}
        breakdown = estimate_context([prompt], details=details)
        emit_context_metrics(summary_agent, breakdown, call_id=call_id, details=details)
        try:
            response = await summary_model.ainvoke(
                [prompt], config={"run_id": run_id, "metadata": {"model_call_id": call_id}},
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
                exc, "摘要请求失败；原因：{}", error_reason(exc),
                level="WARNING", agent=summary_agent, call_id=call_id,
            )
            raise
        return text

    summary_runner = RunnableLambda(invoke_summary_once).with_retry(
        retry_if_exception_type=RETRY_ERRORS,
        stop_after_attempt=cfg.agent.execution.model_retries + 1,
        exponential_jitter_params={"initial": 5.0, "max": 60.0},
    )

    async def summarize_messages(messages: Sequence[BaseMessage]) -> str:
        """一次生成摘要提示，物理重试复用同一份文本。"""
        rendered = _render_messages_for_summary(messages)
        prompt = HumanMessage(content=summary_prompt.format(messages=rendered))
        return await summary_runner.ainvoke(prompt)

    @wrap_model_call(
        state_schema=SummarizationMiddleware.state_schema,
        name="WorkingSummarizationMiddleware",
    )
    async def summarize(
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """按请求计算保留量，隔离并发摘要的附件引用。"""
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
            model=summary_model,
            backend=backend,
            budget=budget,
            trigger=trigger,
            keep=("tokens", keep_tokens),
            token_counter=count_context_tokens,
            trim_tokens_to_summarize=None,
            summarizer=summarize_messages,
        )

        async def call_prepared(prepared: ModelRequest) -> ModelResponse:
            """失效官方摘要剥离推理后沿用的估值，再交给最终输入层。"""
            if prepared.messages is request.messages:
                return await handler(prepared)
            sources = {message.id: message for message in request.messages if message.id}
            messages = [reconcile_message(message, sources.get(message.id)) for message in prepared.messages]
            return await handler(prepared.override(messages=messages))

        return await middleware.awrap_model_call(request, call_prepared)

    return summarize
