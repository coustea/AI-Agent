"""记录 Agent、模型和工具的生命周期与调用关系。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from uuid import uuid4

from langchain.agents.middleware.types import (
    AgentMiddleware,
    AgentState,
    ModelRequest,
    ModelResponse,
    ToolCallRequest,
)
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.config import get_config
from langgraph.errors import GraphBubbleUp
from langgraph.runtime import Runtime
from langgraph.types import Command
from loguru import logger

from app.agent.harness.context.messages import (
    compact_tool_args,
    extract_command_messages,
    extract_message_text,
    redact_data_url,
)
from app.agent.harness.context.tokens import estimate_context
from app.agent.harness.metrics import (
    emit_context_metrics,
    emit_usage_metrics,
    extract_cached_tokens,
    publish_event,
)
from app.agent.runtime.contracts import ChatPrincipal
from app.agent.runtime.model import ACTIVE_MODEL_STREAM, ModelStreamState
from app.core.logger import CURRENT_CALL_ID, error_reason, log_exception, redact_log

# 长耗时调用每 15 秒输出一次运行中心跳；模型静默超过 3 秒向前端推送阶段提示。
HEARTBEAT_INTERVAL = 15.0
SILENT_PROGRESS_THRESHOLD = 3.0


def compact(value: Any, limit: int = 160) -> str:
    """把文本或参数压成单行摘要，超长时截断并标注剩余字符数。"""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    # 先脱敏内联 Base64 再压缩空白，保证单行日志不携带二进制数据且便于阅读。
    text = " ".join(redact_data_url(text).split())
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + f"…（+{len(text) - limit} 字符）"


def compact_tail(text: str, limit: int = 300) -> str:
    """按行折叠为单行摘要，超长时保留前三行与末尾两行，避免真实错误被截掉。"""
    lines = [line.strip() for line in redact_data_url(text).splitlines() if line.strip()]
    flat = " / ".join(lines)
    if len(flat) <= limit:
        return flat

    def part(items: list[str]) -> str:
        """截短单行，避免一条超长路径挤掉其他关键信息。"""
        return " / ".join(item if len(item) <= 80 else item[:80] + "…" for item in items)

    if len(lines) == 1:
        # 单行超长时保留首尾各半，避免真实错误位于末尾时被截掉。
        half = (limit - 3) // 2
        return f"{lines[0][:half]} … {lines[0][-half:]}"
    combined = f"{part(lines[:3])} … {part(lines[-2:])}"
    return combined if len(combined) <= limit else combined[:limit]


def _format_usage(usage: dict[str, Any] | None) -> str:
    """将模型真实用量压成单行摘要（含缓存命中量），无用量时返回空串。"""
    if not isinstance(usage, dict):
        return ""
    inp = usage.get("input_tokens")
    out = usage.get("output_tokens")
    if inp is None and out is None:
        return ""
    # 缓存命中量单独拼接，只有确实大于 0 时才展示，避免日志出现无意义的 cached=0。
    cached = extract_cached_tokens(usage)
    summary = f"usage={inp}/{out}"
    return f"{summary} (cached={cached})" if cached > 0 else summary


def model_result(message: AIMessage) -> str:
    """汇总单行的结束原因、工具调用与实际用量，不输出正文。"""
    parts = [f"finish={message.response_metadata.get('finish_reason', '未提供')}"]
    if message.tool_calls:
        # 工具摘要只列名称与参数键名，不输出参数值，避免日志泄露文件内容。
        parts.append(
            "tools="
            + ", ".join(
                f"{call['name']}({', '.join(sorted(call['args']))})"
                for call in message.tool_calls
            )
        )
    if usage_text := _format_usage(message.usage_metadata):
        parts.append(usage_text)
    return " · ".join(parts)


def duration(elapsed_ms: int) -> str:
    """将共享的实际毫秒数按前端 IEEE-754 toFixed(1) 规则显示为毫秒或一位小数的秒。"""
    if elapsed_ms < 1000:
        return f"{elapsed_ms} ms"
    # 用十进制四舍五入而非二进制浮点格式化，和前端 toFixed(1) 展示保持一致。
    rounded = Decimal(elapsed_ms / 1000).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return f"{rounded} s"


class _TraceEmitter:
    """封装同一智能体的结构化日志与 progress 事件发送逻辑。"""

    def __init__(
        self,
        agent_name: str,
        *,
        principal: ChatPrincipal,
    ) -> None:
        """记录会话身份，并按图步骤跟踪模型尝试次数。"""
        self.agent_name = agent_name
        self.principal = principal
        self._model_attempts: dict[tuple[Any, ...], int] = {}

    def log(
        self,
        action: str,
        detail: str = "",
        *,
        level: str = "INFO",
        phase: str = "",
        name: str = "",
        call_id: str = "",
        parent_call_id: str | None = None,
        exception: BaseException | None = None,
    ) -> None:
        """绑定调用身份，工具日志保留原名，异常日志关联完整原因与堆栈。"""
        # 统一绑定上下文身份字段，便于按会话/调用链路检索日志。
        fields = {
            "agent": self.agent_name, "phase": phase, "tool": name if phase == "tool" else "",
            "action": action, "call_id": call_id, "parent_call_id": parent_call_id,
            "user_id": self.principal.user_id, "conversation_id": self.principal.conversation_id,
        }
        # 工具日志带工具名前缀，模型日志保持纯动作描述。
        message = f"{name} {action}" if phase == "tool" else action
        if detail:
            message += " · " + detail
        # 有异常时走统一异常日志（含脱敏与堆栈），否则普通结构化日志。
        if exception is not None:
            log_exception(exception, message, level=level, **fields)
        else:
            logger.bind(**fields).log(level, message)

    async def _run_watchdog(
        self,
        *,
        mono_start: float,
        phase: str,
        name: str,
        call_id: str,
        parent_call_id: str | None,
        event: dict[str, Any],
        stream_state: ModelStreamState | None,
    ) -> None:
        """长耗时调用周期输出运行心跳；模型调用额外在静默窗口向前端直推实时阶段说明。"""
        next_hb = mono_start + HEARTBEAT_INTERVAL
        if phase != "model" or stream_state is None:
            while True:
                await asyncio.sleep(max(0.01, next_hb - time.monotonic()))
                now = time.monotonic()
                self.log(
                    f"运行中 {duration(int((now - mono_start) * 1000))}",
                    phase=phase, name=name, call_id=call_id, parent_call_id=parent_call_id,
                )
                next_hb = now + HEARTBEAT_INTERVAL

        last_silent_push_at: float | None = None
        while True:
            now = time.monotonic()
            # 分片或重试都会刷新最近活动时间；重试等待期间从重试发生时重新计算静默时长。
            last_activity = max(
                stream_state.last_chunk_at or stream_state.started_at,
                stream_state.last_retry_at or stream_state.started_at,
            )
            idle = now - last_activity
            if (
                SILENT_PROGRESS_THRESHOLD > 0
                and idle >= SILENT_PROGRESS_THRESHOLD
                and (last_silent_push_at is None or last_silent_push_at < last_activity)
            ):
                # 每个静默窗口只推送一次提示，有新分片或新重试后才重新计数。
                retrying = stream_state.retries > 0 and (
                    stream_state.last_chunk_at is None
                    or (stream_state.last_retry_at or 0) > stream_state.last_chunk_at
                )
                if retrying:
                    hint = f"模型连接中断，正在自动重试（第 {stream_state.retries} 次）"
                elif stream_state.chunks == 0:
                    hint = "等待模型响应"
                else:
                    hint = "正在生成工具参数或后续内容"
                publish_event({
                    **event,
                    "state": "running",
                    "heartbeat": True,
                    "elapsed_ms": max(1, int((now - mono_start) * 1000)),
                    "detail": hint,
                })
                last_silent_push_at = now
            if now >= next_hb:
                hb_detail = (
                    f"stage={stream_state.stage} chunks={stream_state.chunks} "
                    f"thinking={stream_state.thinking_chars} text={stream_state.text_chars} "
                    f"idle={idle:.1f}s retry={stream_state.retries}"
                )
                self.log(
                    f"运行中 {duration(int((now - mono_start) * 1000))}",
                    hb_detail,
                    phase=phase, name=name, call_id=call_id, parent_call_id=parent_call_id,
                )
                next_hb = now + HEARTBEAT_INTERVAL
            # 下次唤醒取“下一个心跳”与“下一个静默阈值”中更早者。
            until_hb = max(0.01, next_hb - now)
            if SILENT_PROGRESS_THRESHOLD > 0:
                until_silent = (
                    max(0.01, SILENT_PROGRESS_THRESHOLD - idle)
                    if (last_silent_push_at is None or last_silent_push_at < last_activity)
                    else SILENT_PROGRESS_THRESHOLD
                )
                sleep_for = min(until_hb, until_silent)
            else:
                sleep_for = until_hb
            await asyncio.sleep(sleep_for)

    @asynccontextmanager
    async def observe(
        self,
        *,
        phase: str,
        name: str,
        call_id: str,
        detail: str = "",
        args: dict[str, Any] | None = None,
        stream_state: ModelStreamState | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """为一次模型或工具调用计时、挂载周期心跳与静默期状态推送，并发送开始与终态事件。"""
        mono_start = time.monotonic()
        try:
            metadata = get_config().get("metadata", {})
        except (KeyError, RuntimeError):
            # 独立执行时没有 LangGraph 配置，退化为空元数据。
            metadata = {}
        parent_call_id = metadata.get("lc_subagent_tool_call_id")
        langgraph_step = metadata.get("langgraph_step")
        attempt = None
        start_detail = detail
        if phase == "model":
            # 同一图步骤内模型可能因重试多次进入本上下文，按步骤键累计尝试次数。
            step_key = (
                parent_call_id,
                metadata.get("langgraph_checkpoint_ns"),
                langgraph_step,
                name,
            )
            attempt = self._model_attempts.get(step_key, 0) + 1
            self._model_attempts[step_key] = attempt
            prefix_parts = []
            if langgraph_step is not None:
                prefix_parts.append(f"step={langgraph_step}")
            prefix_parts.append(f"attempt={attempt}")
            if detail:
                prefix_parts.append(detail)
            start_detail = " ".join(prefix_parts)
        # 事件模板在整次调用复用，running 与终态事件只在末尾增减字段。
        event: dict[str, Any] = {
            "type": "progress",
            "agent": self.agent_name,
            "call_id": call_id,
            "phase": phase,
            "name": name,
            "parent_call_id": parent_call_id,
            "step": langgraph_step,
            **({"attempt": attempt} if attempt is not None else {}),
        }
        outcome: dict[str, Any] = {"state": "completed", "detail": "", "attempt": attempt}
        failure: Exception | None = None
        self.log("开始", start_detail, phase=phase, name=name, call_id=call_id, parent_call_id=parent_call_id)
        publish_event({**event, "state": "running", "elapsed_ms": 0, **({"args": args} if args is not None else {})})

        watchdog = asyncio.create_task(
            self._run_watchdog(
                mono_start=mono_start,
                phase=phase,
                name=name,
                call_id=call_id,
                parent_call_id=parent_call_id,
                event=event,
                stream_state=stream_state,
            )
        )
        token = CURRENT_CALL_ID.set(call_id)
        try:
            yield outcome
        except (asyncio.CancelledError, GraphBubbleUp):
            # 取消与 LangGraph 内部跳转（如中断/恢复）不算失败，记录专用文案后继续传播。
            cancel_detail = "前台命令已终止" if phase == "tool" and name == "execute" else "调用已取消"
            outcome.update(state="cancelled", result=cancel_detail)
            raise
        except Exception as exc:
            # 异常先脱敏压缩为单行原因，供日志与前端终态事件共用。
            failure = exc
            reason = compact_tail(redact_log(error_reason(exc)))
            outcome.update(state="failed", result=f"{detail} · {reason}" if phase == "model" else reason)
            raise
        finally:
            # 无论成功、失败或取消都停止看门狗、恢复上下文并发送唯一终态事件。
            watchdog.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watchdog
            CURRENT_CALL_ID.reset(token)
            elapsed = int((time.monotonic() - mono_start) * 1000)
            state = outcome["state"]
            label = {"completed": "完成", "failed": "失败", "cancelled": "已取消"}[state]
            if phase == "tool":
                # 工具没有显式结果时补“无输出”，避免结果字段为空字符串。
                outcome["result"] = outcome.get("result") or "无输出"
            self.log(
                f"{label} {duration(elapsed)}",
                outcome.get("result") or outcome["detail"],
                level="WARNING" if state == "failed" else "INFO",
                phase=phase, name=name, call_id=call_id,
                parent_call_id=parent_call_id, exception=failure,
            )
            # 检索来源等附加字段在终态一并带给前端。
            if outcome.get("sources"):
                event["sources"] = outcome["sources"]
            publish_event({**event, "state": state, "elapsed_ms": elapsed, "result": outcome.get("result", "")})


def _summarize_tool_outcome(
    name: str,
    call_id: str,
    result: ToolMessage | Command,
    outcome: dict[str, Any],
) -> None:
    """从普通工具回执或 Command 中提取终态摘要、失败状态及检索来源元数据。"""
    messages = extract_command_messages(result)
    todos = dict(result.update or ()).get("todos") if isinstance(result, Command) else None
    for message in messages:
        if not isinstance(message, ToolMessage) or message.tool_call_id != call_id:
            continue
        text = extract_message_text(message.content) or "无输出"
        if name == "execute" and text == "<no output>":
            text = "无输出"
        failed = message.status == "error"
        if name == "search_knowledge" and message.artifact and not failed:
            # 检索工具把来源列表放在 artifact，这里转成前端可展示的 sources 与结果数。
            outcome["sources"] = message.artifact
            outcome["result"] = f"检索到 {len(message.artifact)} 篇资料"
            continue
        exit_code = None
        if name == "execute" and isinstance(message.artifact, dict):
            # Shell 退出码非零同样视为工具失败，并附在摘要最前面方便定位。
            exit_code = message.artifact.get("exit_code")
            failed = failed or exit_code not in (None, 0)
        if failed:
            outcome["state"] = "failed"
        summary = compact_tail(redact_log(text), 300)
        if exit_code is not None and failed:
            summary = f"exit_code={exit_code} · {summary}"
        outcome["result"] = summary
    if isinstance(todos, list) and outcome["state"] == "completed":
        # 待办更新不返回正文，用条数作为结果摘要展示给前端。
        outcome["result"] = f"任务计划已更新，共 {len(todos)} 项"


class ToolTraceMiddleware(AgentMiddleware):
    """外层工具调用观测器：覆盖所有预检拦截、异常转换与结果落盘。"""

    def __init__(
        self,
        agent_name: str,
        *,
        principal: ChatPrincipal,
    ) -> None:
        """初始化工具生命周期记录器。"""
        self._trace = _TraceEmitter(agent_name, principal=principal)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """记录参数预览、耗时与终态，完整回执由图状态管理。"""
        call = request.tool_call
        assert call["id"] is not None
        # 参数预览默认截短为 300 字符；待办列表需要完整展示，因此单独放开限制。
        args = compact_tool_args(call["args"], text_limit=None if call["name"] == "write_todos" else 300)
        if call["name"] == "write_file" and isinstance(call["args"].get("content"), str):
            # 写文件只额外记录字符数与字节数，绝不把正文写进日志。
            args["characters"] = len(call["args"]["content"])
            args["bytes"] = len(call["args"]["content"].encode("utf-8"))
        async with self._trace.observe(
            phase="tool",
            name=call["name"],
            call_id=call["id"],
            detail="args=" + compact(args, 300),
            args=args,
        ) as outcome:
            result = await handler(request)
            _summarize_tool_outcome(call["name"], call["id"], result, outcome)
            return result


def _format_timeout(timeout: Any) -> str:
    """格式化模型超时值：分段超时同时展示读超时与建连超时，标量保持原样。"""
    read = getattr(timeout, "read", None)
    connect = getattr(timeout, "connect", None)
    if read is not None and connect is not None:
        return f"{read}" if connect == read else f"{read}(connect={connect})"
    return str(timeout)


class ModelTraceMiddleware(AgentMiddleware):
    """记录最终模型请求的上下文、流式进度、用量与耗时。"""

    def __init__(
        self,
        agent_name: str,
        *,
        principal: ChatPrincipal,
        input_budget: int = 0,
    ) -> None:
        """初始化模型生命周期记录器。"""
        self.agent_name = agent_name
        self._input_budget = input_budget
        self._trace = _TraceEmitter(agent_name, principal=principal)

    async def abefore_agent(self, state: AgentState, runtime: Runtime) -> None:
        """记录当前 Agent 启动。"""
        self._trace.log("Agent 开始")

    async def aafter_agent(self, state: AgentState, runtime: Runtime) -> None:
        """记录当前 Agent 正常结束。"""
        self._trace.log("Agent 完成")

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """观测每次物理调用的模型输入估值、流式进度、响应与真实用量，不修改消息。"""
        profile = getattr(request.model, "profile", None) or {}
        image_inputs = profile.get("image_inputs") is not False
        details: dict[str, int] = {}
        breakdown = estimate_context(
            request.messages,
            system_message=request.system_message,
            tools=request.tools,
            details=details,
            image_inputs=image_inputs,
        )
        input_tokens = sum(breakdown.values())

        # 每次物理调用生成独立 call_id，用于关联 context / usage / 终态事件。
        call_id = uuid4().hex
        model = request.model
        parts = [f"model={getattr(model, 'model_name', None) or model.get_name()}"]
        if self._input_budget > 0:
            # 展示估算输入占预算百分比，便于从日志快速识别接近溢出的请求。
            pct = round(input_tokens * 100 / self._input_budget)
            parts.append(f"input_est={input_tokens}/{self._input_budget} ({pct}%)")
        else:
            parts.append(f"input_est={input_tokens}")
        timeout = getattr(model, "request_timeout", None)
        if timeout is not None:
            parts.append(f"timeout={_format_timeout(timeout)}")
        detail = " ".join(parts)

        stream_state = ModelStreamState()
        async with self._trace.observe(
            phase="model",
            name="model",
            call_id=call_id,
            detail=detail,
            stream_state=stream_state,
        ) as outcome:
            emit_context_metrics(
                self.agent_name, breakdown, call_id=call_id,
                attempt=outcome["attempt"], details=details,
            )
            if hasattr(model, "effective_request_summary"):
                self._trace.log(
                    "模型请求参数",
                    model.effective_request_summary(),
                    level="DEBUG",
                    phase="model",
                    name="model",
                    call_id=call_id,
                )
            # 将流状态挂到当前异步上下文，供 ReasoningChatOpenAI 实时写入分片进度。
            stream_token = ACTIVE_MODEL_STREAM.set(stream_state)
            try:
                response = await handler(request)
            except Exception as exc:
                # 请求异常时仍可能有部分用量，尽早上报后再继续抛出。
                emit_usage_metrics(self.agent_name, getattr(exc, "usage_metadata", None), call_id=call_id)
                raise
            finally:
                ACTIVE_MODEL_STREAM.reset(stream_token)

            summaries: list[str] = []
            if stream_state.chunks > 0:
                # TTFT = 首个分片相对请求开始的时间差；无分片时不记录。
                ttft = (
                    (stream_state.first_chunk_at - stream_state.started_at)
                    if stream_state.first_chunk_at is not None
                    else 0.0
                )
                summaries.append(f"ttft={ttft:.1f}s chunks={stream_state.chunks}")
            messages = [message for message in response.result if isinstance(message, AIMessage)]
            for message in messages:
                emit_usage_metrics(self.agent_name, message.usage_metadata, call_id=call_id)
                summaries.append(model_result(message))
            outcome["detail"] = " · ".join(summaries)
            return response
