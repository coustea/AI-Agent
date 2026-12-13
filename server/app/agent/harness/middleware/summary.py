"""官方滚动摘要装配；保留当前轮用户问题，固定关闭思考。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Any
from uuid import uuid4

from deepagents.backends import CompositeBackend
from deepagents.middleware._overflow_clip import _aclip_overflow_tail
from deepagents.middleware.summarization import (
    SUMMARIZATION_EVENT_KEY,
    SUMMARIZATION_SESSION_ID_KEY,
    SummarizationEvent,
    SummarizationMiddleware,
    _cutoff_message_id,
    _drop_bound_reasoning,
    _is_context_overflow,
    _resolve_cutoff_index,
)
from langchain.agents.middleware import AgentMiddleware, wrap_model_call
from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest, ModelResponse
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableLambda
from langgraph.types import Command

from app.agent.harness.context.images import (
    CONTENT_EXCERPT,
    CONTENT_READABLE_STATES,
    CONTENT_REFERENCE,
    IMAGE_CAPTION_FLAG,
    attachment_reference,
    reference_images,
)
from app.agent.harness.context.messages import compact_tool_args, extract_message_text, redact_data_url
from app.agent.harness.context.tokens import (
    count_context_tokens,
    estimate_context,
    estimate_text_tokens,
    reconcile_message,
    replace_message,
)
from app.agent.harness.metrics import emit_context_metrics, emit_usage_metrics
from app.agent.prompts.loader import load_prompt
from app.agent.runtime.model import (
    RETRY_ERRORS,
    ModelProtocolError,
    configure_model_thinking,
    validate_model_response,
)
from app.core.config import AppSettings
from app.core.logger import error_reason, log_exception


def _find_current_user_index(messages: Sequence[BaseMessage]) -> int:
    """定位最后一条非摘要用户提问消息在序列中的索引，不存在返回 -1。"""
    return max(
        (
            index
            for index, msg in enumerate(messages)
            if isinstance(msg, HumanMessage)
            and msg.additional_kwargs.get("lc_source") != "summarization"
        ),
        default=-1,
    )


def _has_unsummarized_earlier_history(messages: Sequence[BaseMessage], current_user: int) -> bool:
    """判断当前轮用户提问之前是否仍有尚未被折叠为单条摘要的更早对话历史。"""
    return current_user > 1 or (
        current_user == 1 and messages[0].additional_kwargs.get("lc_source") != "summarization"
    )


def _shrink_document_excerpts(
    messages: list[BaseMessage],
) -> tuple[list[BaseMessage], list[BaseMessage]]:
    """本轮输入超预算时先将可缩减的文档正文块收敛为全文引用，保留用户文字与全部图片顺序。"""
    updated = messages
    replacements: list[BaseMessage] = []
    for index, msg in enumerate(messages):
        if not isinstance(msg, HumanMessage) or isinstance(msg.content, str):
            continue
        new_content = msg.content
        for pos, block in enumerate(msg.content):
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            ref = block.get("extras")
            if (
                not isinstance(ref, dict)
                or not ref.get("stored")
                or ref.get("kind") == "image"
                or ref.get("content_state") not in CONTENT_READABLE_STATES
            ):
                continue
            compact_text = attachment_reference({**ref, "content_state": CONTENT_EXCERPT})
            if len(str(block.get("text") or "")) <= len(compact_text):
                continue
            if new_content is msg.content:
                new_content = list(msg.content)
            clean_ref = {**ref, "content_state": CONTENT_REFERENCE}
            new_content[pos] = {"type": "text", "text": compact_text, "extras": clean_ref}
        if new_content is not msg.content:
            replaced = replace_message(msg, content=new_content)
            if updated is messages:
                updated = list(messages)
            updated[index] = replaced
            # 写回图状态的替换消息剥离瞬时图片身份说明，防止污染持久状态。
            persisted_content = [
                block
                for block in new_content
                if not (
                    isinstance(block, dict)
                    and isinstance(block.get("extras"), dict)
                    and block["extras"].get(IMAGE_CAPTION_FLAG)
                )
            ]
            persisted = (
                replace_message(msg, content=persisted_content)
                if len(persisted_content) != len(new_content)
                else replaced
            )
            replacements.append(persisted)
    return updated, replacements


def effective_messages(original: list[BaseMessage], event: SummarizationEvent | None) -> list[BaseMessage]:
    """将图状态中的摘要事件应用于当前消息序列，并还原跨工具链摘要时受保护的本轮提问。"""
    if event is None:
        return original
    projected = SummarizationMiddleware._apply_event_to_messages(original, event)
    preserved_id = event.get("preserved_user_id")
    preserved_msg = event.get("preserved_user_message")
    if (preserved_id or preserved_msg is not None) and projected:
        # 优先从原始状态按 ID 取最新版本，确保文档缩减等状态替换不会被旧引用覆盖。
        latest_user = next(
            (msg for msg in original if preserved_id and msg.id == preserved_id),
            preserved_msg,
        )
        if latest_user is not None and not any(
            (preserved_id and msg.id == preserved_id) or msg is latest_user
            for msg in projected[1:]
        ):
            projected = [projected[0], latest_user, *projected[1:]]
    by_id = {message.id: message for message in original if message.id}
    return [reconcile_message(message, by_id.get(message.id)) for message in projected]


class BudgetedSummary(SummarizationMiddleware):
    """使用 Harness 配置的硬上限执行官方压缩，任何轮次均保护当前轮用户完整图文顺序。"""

    def __init__(self, *, budget: int, **kwargs: Any) -> None:
        """保存 Harness 输入预算，避免依赖外部模型 profile。"""
        super().__init__(**kwargs)
        self.budget = budget

    def _get_effective_messages(self, request: ModelRequest) -> list[BaseMessage]:
        """恢复官方摘要投影并使框架修改过的消息成本失效。"""
        return effective_messages(request.messages, request.state.get(SUMMARIZATION_EVENT_KEY))

    def _determine_cutoff_index(self, messages: list[BaseMessage]) -> int:
        """存在更早未摘要历史时优先在当前用户提问前截断，否则允许对本轮旧工具链分段压缩。"""
        cutoff = super()._determine_cutoff_index(messages)
        current_user = _find_current_user_index(messages)
        if _has_unsummarized_earlier_history(messages, current_user) and cutoff > current_user:
            return current_user
        return cutoff

    def _partition_messages(
        self, messages: list[BaseMessage], cutoff_index: int,
    ) -> tuple[list[BaseMessage], list[BaseMessage]]:
        """在摘要分界处校正保留消息的估值，让后续溢出判断使用实际发送的正文。"""
        covered, kept = super()._partition_messages(messages, cutoff_index)
        return covered, [reconcile_message(_drop_bound_reasoning(msg), msg) for msg in kept]

    def _input_budget(self, request: ModelRequest) -> int:
        """返回配置中的输入预算，兼容没有模型 profile 的本地供应商。"""
        return self.budget

    def _resolve_state_cutoff(
        self,
        *,
        effective: list[BaseMessage],
        cutoff_index: int,
        previous_event: SummarizationEvent | None,
        state_messages: list[BaseMessage],
    ) -> int:
        """将有效消息序列的分界索引精确映射回原始图状态索引。"""
        if cutoff_index < len(effective) and effective[cutoff_index].id:
            target_id = effective[cutoff_index].id
            matched = next(
                (idx for idx, msg in enumerate(state_messages) if msg.id == target_id),
                None,
            )
            if matched is not None:
                return matched
        if previous_event is None:
            return cutoff_index
        prefix_count = 2 if previous_event.get("preserved_user_id") else 1
        prior_cutoff = _resolve_cutoff_index(state_messages, previous_event)
        return max(0, prior_cutoff + cutoff_index - prefix_count)

    async def _acall_with_budget(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse | ExtendedModelResponse]],
        *,
        error: Exception | None = None,
        rejected: ModelRequest | None = None,
    ) -> tuple[ModelResponse | ExtendedModelResponse, list[BaseMessage]]:
        """超预算时依次卸载尾部工具结果、缩减本轮文档片段，仍超限时明确抛出溢出错误。"""
        original = rejected if rejected is not None else request
        replacements: list[BaseMessage] = []
        if error is not None or self._over_budget(request):
            messages, tail_replacements = await _aclip_overflow_tail(
                request.messages,
                self._backend,
                keep=("tokens", 1),
                max_input_tokens=self._get_profile_limits(),
                token_counter=self.token_counter,
                large_tool_results_prefix=self._large_tool_results_prefix,
            )
            if tail_replacements:
                by_id = {msg.id: msg for msg in request.messages if msg.id}
                messages = [reconcile_message(msg, by_id.get(msg.id)) for msg in messages]
                tail_replacements = [
                    reconcile_message(msg, by_id.get(msg.id)) for msg in tail_replacements
                ]
                replacements.extend(tail_replacements)
                request = request.override(messages=messages)
            if self._over_budget(request) or (error is not None and not tail_replacements):
                shrunk, doc_replacements = _shrink_document_excerpts(request.messages)
                if doc_replacements:
                    replacements.extend(doc_replacements)
                    request = request.override(messages=shrunk)
            self._check_reduction(original, request, error)
        try:
            return await handler(request), replacements
        except Exception as exc:
            if not _is_context_overflow(exc):
                raise
            if error is not None or replacements:
                self._raise_recovery_exhausted(exc)
            return await self._acall_with_budget(request, handler, error=exc)

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse | ExtendedModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """执行带预算摘要：即使首轮长工具链压缩，也完整保留当前提问图文顺序与工具配对。"""
        effective = self._get_effective_messages(request)
        total_tokens = self._count_tokens(effective, request.system_message, request.tools)
        truncated_messages, truncate_modified = self._truncate_args(effective, total_tokens)
        if truncate_modified:
            total_tokens = self._count_tokens(truncated_messages, request.system_message, request.tools)
        should_summarize = (
            self._should_summarize(truncated_messages, total_tokens)
            or self._over_budget(request, total_tokens)
        )

        overflow_error: Exception | None = None
        if not should_summarize:
            try:
                return await handler(request.override(messages=truncated_messages))
            except Exception as exc:
                if not _is_context_overflow(exc):
                    raise
                overflow_error = exc

        current_user = _find_current_user_index(truncated_messages)
        cutoff_index = self._determine_cutoff_index(truncated_messages)
        # 若更早历史已切完但当前轮自身仍超硬预算，进一步允许压缩当前轮内更早的工具配对。
        if (
            current_user >= 0
            and cutoff_index == current_user
            and (
                overflow_error is not None
                or self._count_tokens(
                    truncated_messages[current_user:], request.system_message, request.tools,
                )
                >= self.budget
            )
        ):
            cutoff_index = super()._determine_cutoff_index(truncated_messages)

        preserved_user: BaseMessage | None = None
        if current_user >= 0 and cutoff_index > current_user:
            cutoff_index = self._lc_helper._find_safe_cutoff_point(truncated_messages, cutoff_index)
            prefix_before_user = truncated_messages[:current_user]
            older_turn_steps = truncated_messages[current_user + 1 : cutoff_index]
            if not older_turn_steps and not _has_unsummarized_earlier_history(
                truncated_messages, current_user,
            ):
                response, replacements = await self._acall_with_budget(
                    request.override(messages=truncated_messages), handler, error=overflow_error,
                )
                return self._with_replacements(response, replacements)
            preserved_user = truncated_messages[current_user]
            to_offload = [*prefix_before_user, *older_turn_steps]
            to_summarize = [*prefix_before_user, preserved_user, *older_turn_steps]
            _, preserved_messages = self._partition_messages(truncated_messages, cutoff_index)
        else:
            if cutoff_index <= 0:
                response, replacements = await self._acall_with_budget(
                    request.override(messages=truncated_messages), handler, error=overflow_error,
                )
                return self._with_replacements(response, replacements)
            to_offload, preserved_messages = self._partition_messages(
                truncated_messages, cutoff_index,
            )
            to_summarize = to_offload

        backend = self._backend
        offloaded_media, _failed_media = await self._aoffload_inline_media(backend, to_offload)
        session_id = self._get_session_id(request.state)
        file_path, summary = await asyncio.gather(
            self._aoffload_to_backend(backend, offloaded_media, session_id),
            self._acreate_summary(to_summarize),
        )
        new_messages = self._build_new_messages_with_path(summary, file_path)

        previous_event = request.state.get(SUMMARIZATION_EVENT_KEY)
        state_messages = request.state.get("messages", [])
        state_cutoff_index = self._resolve_state_cutoff(
            effective=truncated_messages,
            cutoff_index=cutoff_index,
            previous_event=previous_event,
            state_messages=state_messages,
        )
        new_event: dict[str, Any] = {
            "cutoff_index": state_cutoff_index,
            "cutoff_message_id": _cutoff_message_id(state_messages, state_cutoff_index),
            "summary_message": new_messages[0],
            "file_path": file_path,
            "created_at_index": len(state_messages),
        }
        if preserved_user is not None:
            new_event["preserved_user_id"] = preserved_user.id
            new_event["preserved_user_message"] = preserved_user

        modified_messages = [
            *new_messages,
            *([preserved_user] if preserved_user is not None else []),
            *preserved_messages,
        ]
        modified_request = request.override(messages=modified_messages)
        modified_tokens = self._count_tokens(
            modified_messages, request.system_message, request.tools,
        )
        # 摘要已显著缩减且回到预算内时先直接请求，不无条件丢弃当前轮文档正文；若仍溢出再由异常分支降级。
        retry_error = (
            None
            if modified_tokens < total_tokens and modified_tokens <= self.budget
            else overflow_error
        )
        response, new_state_tail = await self._acall_with_budget(
            modified_request,
            handler,
            error=retry_error,
            rejected=request.override(messages=truncated_messages),
        )
        update: dict[str, Any] = {
            SUMMARIZATION_EVENT_KEY: new_event,
            SUMMARIZATION_SESSION_ID_KEY: session_id,
        }
        if new_state_tail:
            update["messages"] = list(new_state_tail)
        return ExtendedModelResponse(model_response=response, command=Command(update=update))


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
                f"{call.get('name', '?')}({compact_tool_args(call['args'], text_limit=300)})"
                for call in message.tool_calls
            )
            parts.append(f"[工具调用] {calls}")
        if isinstance(message, ToolMessage):
            tool_name = message.name or "tool"
            parts.append(f"[工具结果 name={tool_name} id={message.tool_call_id}]")
        body = "\n".join(part for part in parts if part) or "（空消息）"
        lines.append(f"{role}: {body}")
    return "\n\n".join(lines)


def _fit_summary_text(text: str, max_tokens: int) -> str:
    """将过长的待摘要正文裁剪至目标预算内，保留开头背景与末尾最新进展。"""
    if max_tokens <= 0 or estimate_text_tokens(text) <= max_tokens:
        return text
    marker = "\n\n[...中间内容因超出摘要输入预算已省略...]\n\n"
    marker_tokens = estimate_text_tokens(marker)
    available_tokens = max(64, max_tokens - marker_tokens)
    current = text
    for _ in range(4):
        current_tokens = estimate_text_tokens(current)
        if current_tokens <= available_tokens:
            return current
        keep_chars = max(128, int(len(current) * (available_tokens / current_tokens) * 0.92))
        head_chars = int(keep_chars * 0.4)
        tail_chars = max(64, keep_chars - head_chars)
        candidate = f"{current[:head_chars].rstrip()}{marker}{current[-tail_chars:].lstrip()}"
        if estimate_text_tokens(candidate) <= max_tokens:
            return candidate
        current = candidate
    hard_chars = max(128, int(max_tokens * 0.6))
    half = hard_chars // 2
    return f"{text[:half].rstrip()}{marker}{text[-half:].lstrip()}"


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

    summary_prompt_overhead = estimate_text_tokens(summary_prompt.format(messages=""))
    summary_input_budget = max(512, budget - summary_prompt_overhead - 256)

    async def summarize_messages(messages: Sequence[BaseMessage]) -> str:
        """一次生成摘要提示并约束在输入预算内，物理重试复用同一份文本。"""
        rendered = _fit_summary_text(_render_messages_for_summary(messages), summary_input_budget)
        prompt = HumanMessage(content=summary_prompt.format(messages=rendered))
        return await summary_runner.ainvoke(prompt)

    @wrap_model_call(
        state_schema=SummarizationMiddleware.state_schema,
        name="WorkingSummarizationMiddleware",
    )
    async def summarize(
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse | ExtendedModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """按请求计算保留量，隔离并发摘要。"""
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

        return await middleware.awrap_model_call(request, handler)

    return summarize
