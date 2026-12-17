"""官方滚动摘要装配；保留当前轮用户问题，固定关闭思考，Token 估算统一走 ModelGate。"""

from __future__ import annotations

import asyncio
import time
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
from langgraph.types import Command

from app.agent.harness.context.images import reference_images
from app.agent.harness.context.messages import (
    compact_tool_args,
    effective_messages,
    extract_message_text,
    find_last_user_index,
    redact_data_url,
    shrink_document_excerpts,
)
from app.agent.harness.metrics import emit_context_metrics, emit_usage_refresh, publish_event
from app.agent.prompts.loader import load_prompt
from app.agent.runtime.model import (
    MODEL_RETRY_OBSERVER,
    ModelProtocolError,
    configure_model_thinking,
    validate_model_response,
)
from app.agent.runtime.model_gate import ModelGateError, ModelRuntime, get_default_model_runtime
from app.core.config import AppSettings
from app.core.logger import error_reason, log_exception


# 摘要后保留近期原文占触发阈值的系数（例如 0.80 触发时保留 0.40 可用历史），天然防抖且免配置冲突。
_SUMMARY_KEEP_FACTOR = 0.5


def _has_unsummarized_earlier_history(messages: Sequence[BaseMessage], current_user: int) -> bool:
    """判断当前轮用户提问之前是否仍有尚未被折叠为单条摘要的更早对话历史。"""
    return current_user > 1 or (
        current_user == 1 and messages[0].additional_kwargs.get("lc_source") != "summarization"
    )


def _unused_sync_counter(*_args: Any, **_kwargs: Any) -> int:
    """保留框架构造签名；任何同步 Token 计数调用都明确失败，必须走异步 ModelGate 运行时。"""
    raise ModelGateError("同步 Token 计数已移除，请使用 ModelRuntime 异步估算")


class BudgetedSummary(SummarizationMiddleware):
    """使用 ModelGate 规格推导的输入预算执行官方压缩，任何轮次均保护当前轮用户完整图文顺序。"""

    def __init__(
        self,
        *,
        budget: int,
        runtime: ModelRuntime,
        agent_name: str = "tutor",
        **kwargs: Any,
    ) -> None:
        """保存 Harness 输入预算与 ModelGate 运行时。"""
        kwargs.setdefault("token_counter", _unused_sync_counter)
        super().__init__(**kwargs)
        self.budget = budget
        self.runtime = runtime
        self.agent_name = agent_name

    def _get_effective_messages(self, request: ModelRequest) -> list[BaseMessage]:
        """恢复官方摘要投影。"""
        return effective_messages(request.messages, request.state.get(SUMMARIZATION_EVENT_KEY))

    async def _count_request(
        self,
        request: ModelRequest,
        messages: list[BaseMessage] | None = None,
    ) -> int:
        """通过 ModelGate 批量估算消息、系统提示词与工具定义的总输入 Token。"""
        counts = await self.runtime.tokenize_context(
            request.messages if messages is None else messages,
            system_message=request.system_message,
            tools=request.tools,
        )
        return counts.total

    async def _count_messages(self, messages: list[BaseMessage]) -> tuple[int, tuple[int, ...]]:
        """只统计消息序列并返回逐条消息 Token，供摘要分界计算。"""
        return await self.runtime.tokenize_messages(messages)

    def _base_cutoff_with_counts(
        self,
        messages: list[BaseMessage],
        message_tokens: Sequence[int],
    ) -> int:
        """按 keep 策略和已有逐条 Token 计算分界，避免同步 Token 回调。"""
        if not messages:
            return 0
        kind, value = self._lc_helper.keep
        if kind == "tokens":
            target = int(value)
        elif kind == "fraction":
            target = int(self.budget * float(value))
        elif kind == "messages":
            keep_count = int(value)
            if len(messages) <= keep_count:
                return 0
            return self._lc_helper._find_safe_cutoff_point(
                messages, len(messages) - keep_count,
            )
        else:
            return 0
        if target <= 0:
            target = 1
        prefix = [0]
        for tokens in message_tokens:
            prefix.append(prefix[-1] + tokens)
        if prefix[-1] <= target:
            return 0
        left, right = 0, len(messages)
        candidate = len(messages)
        while left < right:
            mid = (left + right) // 2
            suffix = prefix[-1] - prefix[mid]
            if suffix <= target:
                candidate = mid
                right = mid
            else:
                left = mid + 1
        if candidate == len(messages):
            candidate = left
        if candidate >= len(messages):
            if len(messages) == 1:
                return 0
            candidate = len(messages) - 1
        return self._lc_helper._find_safe_cutoff_point(messages, candidate)

    def _partition_messages(
        self,
        messages: list[BaseMessage],
        cutoff_index: int,
    ) -> tuple[list[BaseMessage], list[BaseMessage]]:
        """在摘要分界处切分消息，并对保留消息清理已绑定的推理字段。"""
        covered, kept = super()._partition_messages(messages, cutoff_index)
        return covered, [_drop_bound_reasoning(msg) for msg in kept]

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

    async def _over_budget_async(self, request: ModelRequest, total_tokens: int | None = None) -> bool:
        """基于 ModelGate 估算判断请求是否超出输入预算。"""
        count = total_tokens if total_tokens is not None else await self._count_request(request)
        return count > self.budget

    async def _check_reduction_async(
        self,
        original: ModelRequest,
        reduced: ModelRequest,
        error: Exception | None,
    ) -> None:
        """确认降级确实释放了上下文，且仍不超过硬预算。"""
        reduced_count = await self._count_request(reduced)
        if error is not None and reduced_count >= await self._count_request(original):
            self._raise_recovery_exhausted(error)
        if reduced_count > self.budget:
            raise ContextOverflowError(
                "Context remains above the input budget after compaction; reduce input, tools, or configured output tokens."
            )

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
        if error is not None or await self._over_budget_async(request):
            # keep=("tokens", 1)：非空工具回执按 ModelGate 口径至少 1 Token，等价于全部卸载尾部工具结果。
            messages, tail_replacements = await _aclip_overflow_tail(
                request.messages,
                self._backend,
                keep=("tokens", 1),
                max_input_tokens=self._get_profile_limits(),
                token_counter=lambda _messages: 1,
                large_tool_results_prefix=self._large_tool_results_prefix,
            )
            if tail_replacements:
                replacements.extend(tail_replacements)
                request = request.override(messages=messages)
            if await self._over_budget_async(request) or (error is not None and not tail_replacements):
                shrunk, doc_replacements = shrink_document_excerpts(request.messages)
                if doc_replacements:
                    replacements.extend(doc_replacements)
                    request = request.override(messages=shrunk)
            await self._check_reduction_async(original, request, error)
        try:
            return await handler(request), replacements
        except Exception as exc:
            if not _is_context_overflow(exc):
                raise
            if error is not None or replacements:
                self._raise_recovery_exhausted(exc)
            return await self._acall_with_budget(request, handler, error=exc)

    async def _select_summary_partition(
        self,
        truncated_messages: list[BaseMessage],
        message_tokens: Sequence[int],
        request: ModelRequest,
        overflow_error: Exception | None,
    ) -> tuple[int, BaseMessage | None, list[BaseMessage], list[BaseMessage], list[BaseMessage]]:
        """计算摘要分界点并切分待归档、待摘要与受保护保留消息，始终保护当前轮用户提问。"""
        current_user = find_last_user_index(truncated_messages)
        base_cutoff = self._base_cutoff_with_counts(truncated_messages, message_tokens)
        cutoff_index = base_cutoff
        if (
            _has_unsummarized_earlier_history(truncated_messages, current_user)
            and cutoff_index > current_user
        ):
            cutoff_index = current_user
        if (
            current_user >= 0
            and cutoff_index == current_user
            and (
                overflow_error is not None
                or await self._count_request(
                    request.override(messages=truncated_messages[current_user:]),
                ) >= self.budget
            )
        ):
            cutoff_index = base_cutoff

        if current_user >= 0 and cutoff_index > current_user:
            cutoff_index = self._lc_helper._find_safe_cutoff_point(
                truncated_messages, cutoff_index,
            )
            prefix_before_user = truncated_messages[:current_user]
            older_turn_steps = truncated_messages[current_user + 1 : cutoff_index]
            if older_turn_steps or _has_unsummarized_earlier_history(truncated_messages, current_user):
                preserved_user = truncated_messages[current_user]
                to_offload = [*prefix_before_user, *older_turn_steps]
                to_summarize = [*prefix_before_user, preserved_user, *older_turn_steps]
                _, preserved_messages = self._partition_messages(truncated_messages, cutoff_index)
                return cutoff_index, preserved_user, to_offload, to_summarize, preserved_messages
        elif cutoff_index > 0:
            to_offload, preserved_messages = self._partition_messages(truncated_messages, cutoff_index)
            return cutoff_index, None, to_offload, to_offload, preserved_messages

        return cutoff_index, None, [], [], []

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse | ExtendedModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """执行带预算摘要：即使首轮长工具链压缩，也完整保留当前提问图文顺序与工具配对。"""
        effective = self._get_effective_messages(request)
        counts = await self.runtime.tokenize_context(
            effective, system_message=request.system_message, tools=request.tools,
        )
        total_tokens = counts.total
        message_tokens = counts.message_tokens
        truncated_messages, truncate_modified = self._truncate_args(effective, total_tokens)
        if truncate_modified:
            counts = await self.runtime.tokenize_context(
                truncated_messages, system_message=request.system_message, tools=request.tools,
            )
            total_tokens = counts.total
            message_tokens = counts.message_tokens
        should_summarize = self._should_summarize(truncated_messages, total_tokens) or total_tokens > self.budget

        overflow_error: Exception | None = None
        if not should_summarize:
            try:
                return await handler(request.override(messages=truncated_messages))
            except Exception as exc:
                if not _is_context_overflow(exc):
                    raise
                overflow_error = exc

        cutoff_index, preserved_user, to_offload, to_summarize, preserved_messages = (
            await self._select_summary_partition(
                truncated_messages, message_tokens, request, overflow_error,
            )
        )
        if not to_summarize:
            response, replacements = await self._acall_with_budget(
                request.override(messages=truncated_messages), handler, error=overflow_error,
            )
            return self._with_replacements(response, replacements)

        backend = self._backend
        publish_event({"type": "context_checkpoint", "messages": effective})
        started = time.monotonic()
        progress: dict[str, Any] = {
            "type": "progress", "phase": "summary", "name": "自动压缩上下文",
            "agent": self.agent_name, "call_id": uuid4().hex,
            "state": "running", "attempt": 1, "elapsed_ms": 0,
            "before_tokens": total_tokens,
        }
        publish_event(dict(progress))

        def report_retry(attempt: int, attempts: int) -> None:
            """把物理摘要重试合并至当前压缩操作的同一条进度。"""
            progress.update(attempt=attempt, attempts=attempts,
                            elapsed_ms=int((time.monotonic() - started) * 1000))
            publish_event(dict(progress))

        session_id = self._get_session_id(request.state)
        try:
            offloaded_media, _failed_media = await self._aoffload_inline_media(backend, to_offload)
            file_path = await self._aoffload_to_backend(backend, offloaded_media, session_id)
            retry_token = MODEL_RETRY_OBSERVER.set(report_retry)
            try:
                summary = await self._acreate_summary(to_summarize)
            finally:
                MODEL_RETRY_OBSERVER.reset(retry_token)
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
            modified_tokens = await self._count_request(modified_request)
            retry_error = (
                None
                if modified_tokens < total_tokens and modified_tokens <= self.budget
                else overflow_error
            )

            async def continue_after_compaction(
                ready_request: ModelRequest,
            ) -> ModelResponse | ExtendedModelResponse:
                """保存预算校验后的快照，仅首次交接时提交摘要终态，再继续主模型。"""
                publish_event({"type": "context_checkpoint", "messages": ready_request.messages})
                if progress["state"] == "running":
                    after_tokens = await self._count_request(ready_request)
                    progress.update(
                        state="completed", summary=summary,
                        after_tokens=after_tokens,
                        elapsed_ms=int((time.monotonic() - started) * 1000),
                    )
                    publish_event(dict(progress))
                return await handler(ready_request)

            response, new_state_tail = await self._acall_with_budget(
                modified_request,
                continue_after_compaction,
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
        except asyncio.CancelledError:
            if progress["state"] == "running":
                progress.update(state="cancelled", elapsed_ms=int((time.monotonic() - started) * 1000))
                publish_event(dict(progress))
            raise
        except Exception as exc:
            if progress["state"] == "running":
                progress.update(state="failed", elapsed_ms=int((time.monotonic() - started) * 1000))
                publish_event(dict(progress))
                exc.add_note("上下文压缩未完成，执行进度已保存；可继续执行以重新尝试压缩")
            raise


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


async def _fit_summary_text(runtime: ModelRuntime, text: str, max_tokens: int) -> str:
    """通过 ModelGate 估算裁剪过长摘要输入，保留开头背景与末尾最新进展。"""
    if await runtime.tokenize_text(text) <= max_tokens:
        return text
    marker = "\n\n[...中间内容因超出摘要输入预算已省略...]\n\n"
    if await runtime.tokenize_text(marker) > max_tokens:
        raise ContextOverflowError("摘要预算不足以保留截断标记")
    # 每个候选都由网关计量，保存最后一个合格候选。
    best = marker
    left, right = 1, len(text) - 1
    while left <= right:
        length = (left + right) // 2
        head = length * 2 // 5
        candidate = text[:head] + marker + text[-(length - head):]
        if await runtime.tokenize_text(candidate) <= max_tokens:
            best = candidate
            left = length + 1
        else:
            right = length - 1
    return best


def build_summary_middleware(
    model: BaseChatModel,
    *,
    name: str,
    backend: CompositeBackend,
    cfg: AppSettings,
    runtime: ModelRuntime | None = None,
) -> AgentMiddleware:
    """按 ModelGate 模型规格装配摘要中间件，并固定关闭摘要思考。"""
    active_runtime = runtime or get_default_model_runtime()
    budget = active_runtime.input_budget
    summary_model = configure_model_thinking(
        model,
        enable_thinking=False,
    )
    summary_prompt = load_prompt("middleware/summary", variables=("messages",)).body
    summary_agent = f"{name}_summary"
    trigger = (
        "tokens",
        max(1, int(budget * cfg.agent.context.summary_trigger_ratio)),
    )

    async def summarize_messages(messages: Sequence[BaseMessage]) -> str:
        """约束摘要输入并以非流式调用生成摘要，传输重试由共享模型客户端负责。"""
        summary_prompt_overhead = await active_runtime.tokenize_text(
            summary_prompt.format(messages="")
        )
        summary_input_budget = max(512, budget - summary_prompt_overhead - 256)
        rendered = await _fit_summary_text(
            active_runtime,
            _render_messages_for_summary(messages),
            summary_input_budget,
        )
        prompt = HumanMessage(content=summary_prompt.format(messages=rendered))
        run_id = uuid4()
        call_id = str(run_id)
        counts = await active_runtime.tokenize_context([prompt])
        if counts.total > budget:
            raise ContextOverflowError("完整摘要请求超过模型输入预算")
        details: dict[str, int] = {}
        if counts.media_tokens:
            details["media_tokens"] = counts.media_tokens
        emit_context_metrics(summary_agent, counts, call_id=call_id, details=details)
        try:
            response = await summary_model.ainvoke(
                [prompt], config={"run_id": run_id, "tags": ["nostream"]}, stream=False,
            )
            if isinstance(response, AIMessage):
                emit_usage_refresh(
                    summary_agent,
                    call_id=str(response.response_metadata.get("call_id") or call_id),
                )
                validate_model_response(response)
            text = extract_message_text(response.content).strip()
            if not text:
                raise ModelProtocolError("摘要模型未返回有效摘要")
        except Exception as exc:
            # 失败同样对应一次物理调用，按实际 call_id 通知运行层刷新 Run Usage。
            emit_usage_refresh(
                summary_agent,
                call_id=str(getattr(exc, "call_id", None) or call_id),
            )
            log_exception(
                exc, "摘要请求失败；原因：{}", error_reason(exc),
                level="WARNING", agent=summary_agent, call_id=call_id,
            )
            raise
        return text

    @wrap_model_call(
        state_schema=SummarizationMiddleware.state_schema,
        name="WorkingSummarizationMiddleware",
    )
    async def summarize(
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse | ExtendedModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """按请求计算保留量，隔离并发摘要。"""
        fixed_tokens = await active_runtime.tokenize_context(
            [],
            system_message=request.system_message,
            tools=request.tools,
        )
        available_history = budget - fixed_tokens.total
        if available_history <= 0:
            raise ContextOverflowError(
                "System Prompt 与工具定义已超过 Agent 输入预算，无法通过历史摘要解决"
            )
        keep_ratio = cfg.agent.context.summary_trigger_ratio * _SUMMARY_KEEP_FACTOR
        keep_tokens = max(1, int(available_history * keep_ratio))
        middleware = BudgetedSummary(
            model=summary_model,
            backend=backend,
            budget=budget,
            runtime=active_runtime,
            agent_name=name,
            trigger=trigger,
            keep=("tokens", keep_tokens),
            trim_tokens_to_summarize=None,
            summarizer=summarize_messages,
        )
        return await middleware.awrap_model_call(request, handler)

    return summarize
