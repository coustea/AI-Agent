"""官方滚动摘要装配；保留当前轮用户问题，固定关闭思考。"""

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
from app.agent.harness.context.tokens import (
    count_context_tokens,
    estimate_context,
    estimate_text_tokens,
    reconcile_message,
)
from app.agent.harness.metrics import emit_context_metrics, emit_usage_metrics, publish_event
from app.agent.prompts.loader import load_prompt
from app.agent.runtime.model import (
    MODEL_RETRY_OBSERVER,
    ModelProtocolError,
    configure_model_thinking,
    validate_model_response,
)
from app.core.config import AppSettings
from app.core.logger import error_reason, log_exception


# 摘要后保留近期原文占触发阈值的系数（例如 0.80 触发时保留 0.40 可用历史），天然防抖且免配置冲突。
_SUMMARY_KEEP_FACTOR = 0.5


def _has_unsummarized_earlier_history(messages: Sequence[BaseMessage], current_user: int) -> bool:
    """判断当前轮用户提问之前是否仍有尚未被折叠为单条摘要的更早对话历史。"""
    # 当前提问位于 1 且唯一前序消息就是摘要时，历史已压缩完毕，可允许压缩本轮工具链。
    return current_user > 1 or (
        current_user == 1 and messages[0].additional_kwargs.get("lc_source") != "summarization"
    )


class BudgetedSummary(SummarizationMiddleware):
    """使用 Harness 配置的硬上限执行官方压缩，任何轮次均保护当前轮用户完整图文顺序。"""

    def __init__(self, *, budget: int, agent_name: str = "tutor", **kwargs: Any) -> None:
        """保存 Harness 输入预算，避免依赖外部模型 profile。"""
        super().__init__(**kwargs)
        self.budget = budget
        self.agent_name = agent_name

    def _get_effective_messages(self, request: ModelRequest) -> list[BaseMessage]:
        """恢复官方摘要投影并使框架修改过的消息成本失效。"""
        return effective_messages(request.messages, request.state.get(SUMMARIZATION_EVENT_KEY))

    def _determine_cutoff_index(self, messages: list[BaseMessage]) -> int:
        """存在更早未摘要历史时优先在当前用户提问前截断，否则允许对本轮旧工具链分段压缩。"""
        cutoff = super()._determine_cutoff_index(messages)
        current_user = find_last_user_index(messages)
        # 官方可能给出晚于当前提问的分界；有更早历史时强制截断点前移到当前提问之前。
        if _has_unsummarized_earlier_history(messages, current_user) and cutoff > current_user:
            return current_user
        return cutoff

    def _partition_messages(
        self, messages: list[BaseMessage], cutoff_index: int,
    ) -> tuple[list[BaseMessage], list[BaseMessage]]:
        """在摘要分界处校正保留消息的估值，让后续溢出判断使用实际发送的正文。"""
        covered, kept = super()._partition_messages(messages, cutoff_index)
        # 官方会对保留消息做 bound reasoning 清理，清理后需同步校正 token 缓存。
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
            # 优先按消息稳定 ID 在原始状态中定位分界，摘要投影增删消息后仍能精确映射。
            target_id = effective[cutoff_index].id
            matched = next(
                (idx for idx, msg in enumerate(state_messages) if msg.id == target_id),
                None,
            )
            if matched is not None:
                return matched
        if previous_event is None:
            return cutoff_index
        # 无 ID 时按官方公式偏移：旧事件前缀（摘要 + 可选的受保护用户消息）不参与有效序列。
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
            # 第一层降级：卸载早期大工具结果（保留最近 1 条），比缩减用户文档正文代价更小。
            messages, tail_replacements = await _aclip_overflow_tail(
                request.messages,
                self._backend,
                keep=("tokens", 1),
                max_input_tokens=self._get_profile_limits(),
                token_counter=self.token_counter,
                large_tool_results_prefix=self._large_tool_results_prefix,
            )
            if tail_replacements:
                # 官方卸载函数替换了消息对象，需要按 ID 校正估值缓存。
                by_id = {msg.id: msg for msg in request.messages if msg.id}
                messages = [reconcile_message(msg, by_id.get(msg.id)) for msg in messages]
                tail_replacements = [
                    reconcile_message(msg, by_id.get(msg.id)) for msg in tail_replacements
                ]
                replacements.extend(tail_replacements)
                request = request.override(messages=messages)
            if self._over_budget(request) or (error is not None and not tail_replacements):
                # 第二层降级：仍超预算时把文档摘录片段收敛为全文引用；同时保留用户原始文字与图片顺序。
                shrunk, doc_replacements = shrink_document_excerpts(request.messages)
                if doc_replacements:
                    replacements.extend(doc_replacements)
                    request = request.override(messages=shrunk)
            # 确认确实释放了上下文，否则直接抛出溢出错误，避免无限递归重试。
            self._check_reduction(original, request, error)
        try:
            return await handler(request), replacements
        except Exception as exc:
            if not _is_context_overflow(exc):
                raise
            # 上游仍报上下文溢出：若尚未做过任何降级，允许再执行一轮完整降级；否则耗尽恢复手段。
            if error is not None or replacements:
                self._raise_recovery_exhausted(exc)
            return await self._acall_with_budget(request, handler, error=exc)

    def _select_summary_partition(
        self,
        truncated_messages: list[BaseMessage],
        request: ModelRequest,
        overflow_error: Exception | None,
    ) -> tuple[int, BaseMessage | None, list[BaseMessage], list[BaseMessage], list[BaseMessage]]:
        """计算摘要分界点并切分待归档、待摘要与受保护保留消息，始终保护当前轮用户提问。"""
        current_user = find_last_user_index(truncated_messages)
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

        if current_user >= 0 and cutoff_index > current_user:
            # 分界点落在当前提问之后：把当前提问单独保护，只压缩其前后的历史与本轮旧工具步骤。
            cutoff_index = self._lc_helper._find_safe_cutoff_point(truncated_messages, cutoff_index)
            prefix_before_user = truncated_messages[:current_user]
            older_turn_steps = truncated_messages[current_user + 1 : cutoff_index]
            if older_turn_steps or _has_unsummarized_earlier_history(truncated_messages, current_user):
                preserved_user = truncated_messages[current_user]
                to_offload = [*prefix_before_user, *older_turn_steps]
                # 摘要正文会附带当前提问作为上下文，但受保护消息不进摘要、只保留在有效序列中。
                to_summarize = [*prefix_before_user, preserved_user, *older_turn_steps]
                _, preserved_messages = self._partition_messages(truncated_messages, cutoff_index)
                return cutoff_index, preserved_user, to_offload, to_summarize, preserved_messages
        elif cutoff_index > 0:
            # 分界点在当前提问之前：按官方分段，截断点前的消息进摘要，之后原样保留。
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
        total_tokens = self._count_tokens(effective, request.system_message, request.tools)
        # 官方先截断超长工具参数；截断后真实 token 减少，需重新计数用于后续阈值判断。
        truncated_messages, truncate_modified = self._truncate_args(effective, total_tokens)
        if truncate_modified:
            total_tokens = self._count_tokens(truncated_messages, request.system_message, request.tools)
        # 达到摘要触发比例或超过硬预算时触发摘要，否则直接请求并在溢出异常时再降级。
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
                # 上游判定超窗：记录原因后继续走摘要与降级路径。
                overflow_error = exc

        cutoff_index, preserved_user, to_offload, to_summarize, preserved_messages = (
            self._select_summary_partition(truncated_messages, request, overflow_error)
        )
        if not to_summarize:
            # 没有可摘要内容（例如仅超预算但未到分界点），直接降级路径。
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
            modified_tokens = self._count_tokens(
                modified_messages, request.system_message, request.tools,
            )
            # 摘要已显著缩减且回到预算内时先直接请求，不无条件丢弃当前轮文档正文；若仍溢出再由异常分支降级。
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
                    progress.update(
                        state="completed", summary=summary,
                        after_tokens=self._count_tokens(
                            ready_request.messages, ready_request.system_message, ready_request.tools,
                        ),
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
                # 降级路径产生的消息替换也要写回图状态，保证下一轮不会再次读取超大工具结果。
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
        # 图片与文档片段先转成稳定引用并脱敏 Base64，摘要模型只看到文本与路径。
        text = redact_data_url(extract_message_text(reference_images(message.content))).strip()
        if text:
            parts.append(text)
        if isinstance(message, AIMessage) and message.tool_calls:
            # 工具调用参数保留结构但截短并脱敏，帮助摘要理解历史动作而不泄露密钥。
            calls = ", ".join(
                f"{call.get('name', '?')}({compact_tool_args(call['args'], text_limit=300)})"
                for call in message.tool_calls
            )
            parts.append(f"[工具调用] {calls}")
        if isinstance(message, ToolMessage):
            # 工具结果正文已被压缩或替换为引用，这里仅标注工具名与调用 ID 维持配对语义。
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
    # 迭代按当前估算比例收缩保留字符数，最多 4 轮；保留 40% 开头背景与 60% 末尾进展。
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
    # 估算仍超限时的硬截断兜底，始终基于原文取首尾，避免多轮省略标记叠加。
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
    # 摘要请求固定关闭思考：既减少额外 token，也避免推理字段污染摘要正文。
    summary_model = configure_model_thinking(
        model,
        enable_thinking=False,
    )
    summary_prompt = load_prompt("middleware/summary", variables=("messages",)).body
    summary_agent = f"{name}_summary"
    image_inputs = (getattr(model, "profile", None) or {}).get("image_inputs") is not False

    def token_counter(messages: Any, system_message: Any = None, tools: Any = None) -> int:
        """使用统一 Harness 能力感知估值口径计数。"""
        return count_context_tokens(
            messages, system_message=system_message, tools=tools or (), image_inputs=image_inputs,
        )
    # 触发阈值按输入预算比例换算为 token 数，至少为 1。
    trigger = (
        "tokens",
        max(1, int(budget * cfg.agent.context.summary_trigger_ratio)),
    )

    # 预留提示词模板与安全余量，剩余额度才是可渲染历史正文的上限。
    summary_prompt_overhead = estimate_text_tokens(summary_prompt.format(messages=""))
    summary_input_budget = max(512, budget - summary_prompt_overhead - 256)

    async def summarize_messages(messages: Sequence[BaseMessage]) -> str:
        """约束摘要输入并以非流式调用生成摘要，传输重试由共享模型客户端负责。"""
        rendered = _fit_summary_text(_render_messages_for_summary(messages), summary_input_budget)
        prompt = HumanMessage(content=summary_prompt.format(messages=rendered))
        run_id = uuid4()
        call_id = str(run_id)
        details: dict[str, int] = {}
        breakdown = estimate_context([prompt], details=details)
        emit_context_metrics(summary_agent, breakdown, call_id=call_id, details=details)
        try:
            response = await summary_model.ainvoke(
                [prompt], config={"run_id": run_id, "tags": ["nostream"]}, stream=False,
            )
            if isinstance(response, AIMessage):
                # 先上报真实 usage，再校验响应完整性；即使校验失败也不丢失已产生的消耗记录。
                emit_usage_metrics(summary_agent, response.usage_metadata, call_id=call_id)
                validate_model_response(response)
            text = extract_message_text(response.content).strip()
            if not text:
                raise ModelProtocolError("摘要模型未返回有效摘要")
        except Exception as exc:
            # 失败时同样尝试上报异常附带的 usage，并记录可诊断日志后抛出。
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

    @wrap_model_call(
        state_schema=SummarizationMiddleware.state_schema,
        name="WorkingSummarizationMiddleware",
    )
    async def summarize(
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse | ExtendedModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """按请求计算保留量，隔离并发摘要。"""
        # 系统提示词与工具定义是固定开销，从总预算中扣除后才能得到可用历史额度。
        fixed_tokens = count_context_tokens(
            [],
            system_message=request.system_message,
            tools=request.tools,
            image_inputs=image_inputs,
        )
        available_history = budget - fixed_tokens
        if available_history <= 0:
            # 固定开销本身已超预算，摘要历史无济于事，直接明确报溢出。
            raise ContextOverflowError(
                "System Prompt 与工具定义已超过 Agent 输入预算，无法通过历史摘要解决"
            )

        # 摘要后保留的近期原文自动按触发阈值的一半推导，兼顾上下文完整度与防频繁摘要抖动。
        keep_ratio = cfg.agent.context.summary_trigger_ratio * _SUMMARY_KEEP_FACTOR
        keep_tokens = max(1, int(available_history * keep_ratio))
        # 每次请求创建独立的摘要中间件实例，避免并发请求共享可变状态。
        middleware = BudgetedSummary(
            model=summary_model,
            backend=backend,
            budget=budget,
            agent_name=name,
            trigger=trigger,
            keep=("tokens", keep_tokens),
            token_counter=token_counter,
            trim_tokens_to_summarize=None,
            summarizer=summarize_messages,
        )

        return await middleware.awrap_model_call(request, handler)

    return summarize
