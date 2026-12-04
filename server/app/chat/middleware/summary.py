"""官方滚动摘要装配；固定关闭思考，重试与预算由配置决定。"""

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
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableLambda

from app.chat.messages import extract_message_text, preview_args, redact_data_url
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
from deepagents.backends import CompositeBackend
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


def _collect_attachment_refs(messages: Sequence[BaseMessage]) -> list[dict[str, str]]:
    """从待摘要消息中收集去重后的真实图片附件引用，不重复调用视觉模型。"""
    refs: list[dict[str, str]] = []
    seen: set[str] = set()
    for message in messages:
        if not isinstance(message, HumanMessage):
            continue
        raw_refs = message.additional_kwargs.get("attachment_refs")
        if not isinstance(raw_refs, list):
            continue
        for item in raw_refs:
            if not isinstance(item, dict):
                continue
            stored = str(item.get("stored") or "").strip()
            attachment_id = str(item.get("attachment_id") or "").strip()
            key = attachment_id or stored
            if not stored or key in seen:
                continue
            seen.add(key)
            refs.append({
                "attachment_id": attachment_id,
                "filename": str(item.get("filename") or ""),
                "stored": stored,
                "mime": str(item.get("mime") or ""),
            })
    return refs


def _render_messages_for_summary(messages: Sequence[BaseMessage]) -> str:
    """渲染待摘要消息：剥离任何内联 Base64，保留工具调用配对语义与附件元数据。"""
    lines: list[str] = []
    for message in messages:
        role = message.type.upper()
        parts: list[str] = []
        text = redact_data_url(extract_message_text(message.content)).strip()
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
        if isinstance(message, HumanMessage):
            refs = message.additional_kwargs.get("attachment_refs")
            if isinstance(refs, list) and refs:
                ref_lines = [
                    (
                        f"- 附件 ID：{ref.get('attachment_id') or '未记录'} | "
                        f"文件名：{ref.get('filename') or '未命名'} | "
                        f"文件工具虚拟路径：/{ref.get('stored')} | "
                        f"MIME：{ref.get('mime') or 'image/*'}"
                    )
                    for ref in refs
                    if isinstance(ref, dict) and ref.get("stored")
                ]
                if ref_lines:
                    parts.append("[图片附件元数据]\n" + "\n".join(ref_lines))
        body = "\n".join(part for part in parts if part) or "（空消息）"
        lines.append(f"{role}: {body}")
    return "\n\n".join(lines)


def _ensure_attachment_index(
    summary_text: str,
    messages: Sequence[BaseMessage],
    *,
    max_refs: int = 12,
) -> str:
    """确保历史压缩后的摘要保留真实附件索引与可重新读取路径，不伪造未分析描述。"""
    refs = _collect_attachment_refs(messages)
    if not refs:
        return summary_text
    missing = [ref for ref in refs if ref["stored"] not in summary_text]
    if not missing:
        return summary_text
    kept = missing[-max_refs:]
    lines = ["", "### 历史图片附件索引（原图保留在工作区，可按路径重新调用 review 读取）"]
    if len(missing) > max_refs:
        lines.append(f"- 早期共关联 {len(missing)} 张历史图片，以下保留最近 {max_refs} 项索引（完整历史仍可从数据库查询）：")
    for ref in kept:
        meta = []
        if ref["attachment_id"]:
            meta.append(f"附件 ID：{ref['attachment_id']}")
        if ref["filename"]:
            meta.append(f"文件名：{ref['filename']}")
        meta.append(f"文件工具虚拟路径：/{ref['stored']}")
        if ref["mime"]:
            meta.append(f"类型：{ref['mime']}")
        lines.append("- " + " | ".join(meta))
    return summary_text.rstrip() + "\n" + "\n".join(lines)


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

    async def invoke_summary_once(messages: Sequence[BaseMessage]) -> str:
        """发起一次物理摘要请求，剥离 Base64 并保证历史图片元数据索引不丢失。"""
        rendered = _render_messages_for_summary(messages)
        prompt = HumanMessage(content=summary_prompt.format(messages=rendered))
        run_id = uuid4()
        call_id = str(run_id)
        emit_context_metrics(summary_agent, [prompt], call_id=call_id)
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
        return _ensure_attachment_index(text, messages)

    summary_runner = RunnableLambda(invoke_summary_once).with_retry(
        retry_if_exception_type=RETRY_ERRORS,
        stop_after_attempt=cfg.agent.execution.model_retries + 1,
    )

    cached: tuple[int, BudgetedSummary] | None = None

    @wrap_model_call(
        state_schema=SummarizationMiddleware.state_schema,
        name="WorkingSummarizationMiddleware",
    )
    async def summarize(
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """按当前请求固定开销动态计算保留量，并在预算不变时复用摘要实例。"""
        nonlocal cached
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
        if cached is None or cached[0] != keep_tokens:
            cached = (keep_tokens, BudgetedSummary(
                model=summary_model,
                backend=backend,
                budget=budget,
                trigger=trigger,
                keep=("tokens", keep_tokens),
                token_counter=count_context_tokens,
                trim_tokens_to_summarize=None,
                summarizer=summary_runner.ainvoke,
            ))
        return await cached[1].awrap_model_call(request, handler)

    return summarize
