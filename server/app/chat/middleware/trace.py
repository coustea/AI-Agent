"""记录 Agent、模型和工具的生命周期与调用关系。"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import uuid4

from langchain.agents.middleware.types import (
    AgentMiddleware,
    AgentState,
    ModelRequest,
    ModelResponse,
    ToolCallRequest,
)
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    ToolMessage,
    convert_to_messages,
)
from langchain_core.outputs import ChatGenerationChunk, GenerationChunk
from langchain_core.runnables.config import (
    get_async_callback_manager_for_config,
    patch_config,
    var_child_runnable_config,
)
from langgraph.config import get_config, get_stream_writer
from langgraph.errors import GraphBubbleUp
from langgraph.runtime import Runtime
from langgraph.types import Command
from loguru import logger

from app.chat.messages import (
    extract_message_text,
    extract_reasoning_text,
    has_current_turn_tools,
    has_image_inputs,
    prepare_model_messages,
    preview_args,
    redact_data_url,
)
from app.chat.middleware.tokens import emit_context_metrics, emit_usage_metrics
from app.chat.model import (
    is_unsupported_image_error,
    resolve_image_capability,
    set_image_capability,
    validate_model_response,
)
from app.chat.schemas import RunResult
from app.chat.workspace import ChatPrincipal
from app.config import AppSettings
from app.logger import CURRENT_CALL_ID, error_reason, log_exception, redact_log

class FirstOutputCallback(AsyncCallbackHandler):
    """使用原生流回调观测首次有效正文、思考或工具参数，不保留正文。"""

    def __init__(self) -> None:
        """记录单次请求的起点。"""
        self.started = time.perf_counter()
        self.elapsed_ms: int | None = None

    async def on_llm_new_token(
        self,
        token: str | list[str | dict[str, Any]],
        *,
        chunk: ChatGenerationChunk | GenerationChunk | None = None,
        **kwargs: Any,
    ) -> None:
        """忽略空协议帧，在首个有效分片到达时记录延迟。"""
        if self.elapsed_ms is not None:
            return
        message = chunk.message if isinstance(chunk, ChatGenerationChunk) else None
        if token or (
            isinstance(message, AIMessageChunk)
            and (message.tool_call_chunks or extract_reasoning_text(message))
        ):
            self.elapsed_ms = int((time.perf_counter() - self.started) * 1000)


def compact(value: Any, limit: int = 160) -> str:
    """把文本或参数压成单行摘要，超长时截断并标注剩余字符数。"""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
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
        half = (limit - 3) // 2
        return f"{lines[0][:half]} … {lines[0][-half:]}"
    combined = f"{part(lines[:3])} … {part(lines[-2:])}"
    return combined if len(combined) <= limit else combined[:limit]


def format_tool_args(args: dict[str, Any]) -> str:
    """将实际工具参数脱敏为单行 JSON，并对长文本及总长度明确标注截断。

    Args:
        args: 本次实际入参，不补默认值，也不修改执行或进度事件的数据。

    Returns:
        可用于开始日志的有界参数预览。
    """
    def clean(value: Any) -> Any:
        """先隐藏文本凭据，再截短长文本，保留其余参数结构。"""
        if isinstance(value, str):
            text = redact_log(redact_data_url(value))
            return text if len(text) <= 300 else text[:300] + f"…（省略{len(text) - 300}字符）"
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items()}
        if isinstance(value, list):
            return [clean(item) for item in value]
        return value

    text = redact_log(json.dumps(clean(args), ensure_ascii=False, separators=(",", ":"), default=str))
    return text if len(text) <= 2000 else text[:2000] + "…（参数已截断）"


def format_todos(todos: list[Any]) -> str:
    """完整展示 Todo 条目，使用中文状态并保留未知状态。"""
    states = {"pending": "待执行", "in_progress": "进行中", "completed": "已完成"}
    lines: list[str] = []
    for todo in todos:
        if isinstance(todo, dict) and isinstance(todo.get("content"), str):
            content = " ".join(todo["content"].split())
            status = str(todo.get("status", "未提供"))
            lines.append(f"[{states.get(status, status)}] {content}")
        else:
            lines.append(compact(todo, 120))
    return "\n".join(lines) or "（无任务）"


def model_details(model: BaseChatModel) -> str:
    """显示模型连接与输出配置及 HTTP 超时时限。"""
    fields = model.model_dump(include={
        "model_name", "request_timeout", "openai_api_base", "temperature", "max_tokens",
        "extra_body",
    })
    name = fields.get("model_name") or type(model).__name__
    timeout = fields.get("request_timeout")
    if isinstance(timeout, (int, float)):
        timeout = f"{timeout:g}s"
    detail = f"model={name} · http_timeout={timeout if timeout is not None else '未提供'}"
    detail += f" · base_url={fields.get('openai_api_base') or 'SDK 默认地址'}"
    detail += f" · temperature={fields.get('temperature')} · max_tokens={fields.get('max_tokens')}"
    extra = fields.get("extra_body") or {}
    detail += f" · thinking_parameters={extra}"
    return detail


def model_result(message: AIMessage) -> str:
    """汇总单行的结束原因与工具调用，不输出正文。"""
    parts = [f"finish={message.response_metadata.get('finish_reason', '未提供')}"]
    if message.tool_calls:
        parts.append(
            "tools="
            + ", ".join(
                f"{call['name']}({', '.join(sorted(call['args']))})"
                for call in message.tool_calls
            )
        )
    return " · ".join(parts)


def duration(elapsed_ms: int) -> str:
    """将共享的实际毫秒数按前端规则显示为毫秒或一位小数的秒。"""
    if elapsed_ms < 1000:
        return f"{elapsed_ms} ms"
    seconds = Decimal.from_float(elapsed_ms / 1000).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return f"{seconds} s"


class _TraceEmitter:
    """封装同一智能体的结构化日志与 progress 事件发送逻辑。"""

    def __init__(
        self,
        agent_name: str,
        *,
        result: RunResult,
        principal: ChatPrincipal,
    ) -> None:
        """保存会话身份与本轮共享运行结果。"""
        self.agent_name = agent_name
        self.result = result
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
        fields = {
            "agent": self.agent_name, "phase": phase, "tool": name if phase == "tool" else "",
            "action": action, "call_id": call_id, "parent_call_id": parent_call_id,
            "user_id": self.principal.user_id, "conversation_id": self.principal.conversation_id,
        }
        if phase == "tool":
            message = f"{name} {action}"
            if detail:
                separator = " " if action == "开始" else "，"
                if detail.startswith("\n"):
                    separator = ""
                message += separator + detail
        else:
            message = action + (" · " + detail if detail else "")
        if exception is not None:
            log_exception(exception, message, level=level, **fields)
        else:
            logger.bind(**fields).log(level, message)

    @asynccontextmanager
    async def observe(
        self,
        *,
        phase: str,
        name: str,
        call_id: str,
        detail: str = "",
        args: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """为一次模型或工具调用计时并发送开始与终态事件。"""
        start = time.perf_counter()
        writer = get_stream_writer()
        metadata = get_config().get("metadata", {})
        parent_call_id = metadata.get("lc_subagent_tool_call_id")
        attempt = None
        if phase == "model":
            step = (
                parent_call_id,
                metadata.get("langgraph_checkpoint_ns"),
                metadata.get("langgraph_step"),
                name,
            )
            attempt = self._model_attempts.get(step, 0) + 1
            self._model_attempts[step] = attempt
        event: dict[str, Any] = {
            "type": "progress",
            "agent": self.agent_name,
            "call_id": call_id,
            "phase": phase,
            "name": name,
            "parent_call_id": parent_call_id,
            "step": metadata.get("langgraph_step"),
            **({"attempt": attempt} if attempt is not None else {}),
        }
        outcome: dict[str, Any] = {"state": "completed", "detail": "", "attempt": attempt}
        failure: Exception | None = None
        call_detail = f"attempt={attempt} · {detail}" if attempt is not None else detail
        start_detail = detail
        if phase != "tool":
            start_detail = f"参数：{call_detail}" if call_detail else "参数：无"
        self.log(
            "开始",
            start_detail,
            phase=phase,
            name=name,
            call_id=call_id,
            parent_call_id=parent_call_id,
        )
        writer({
            **event,
            "state": "running",
            "elapsed_ms": 0,
            **({"args": args} if args is not None else {}),
        })

        token = CURRENT_CALL_ID.set(call_id)
        try:
            yield outcome
        except (asyncio.CancelledError, GraphBubbleUp):
            outcome["state"] = "cancelled"
            raise
        except Exception as exc:
            failure = exc
            reason = error_reason(exc)
            outcome.update(
                state="failed",
                detail=(detail + " · " if detail else "")
                + f"{type(exc).__name__} · {compact(reason, 200)}",
            )
            if phase == "tool":
                outcome["result"] = compact_tail(reason, 300)
            raise
        finally:
            CURRENT_CALL_ID.reset(token)
            state = outcome["state"]
            label = {"completed": "完成", "failed": "失败", "cancelled": "已取消"}[state]
            elapsed = int((time.perf_counter() - start) * 1000)
            if state == "cancelled":
                final_detail = (
                    "原因：收到取消信号，已停止等待；本地命令可能仍在运行"
                    if phase == "tool" and name == "execute"
                    else "原因：收到取消信号，调用已停止"
                )
                outcome["result"] = final_detail
            elif phase == "tool":
                # 无输出兜底后，成功终态直接展示有界结果摘要（与前端 progress.result 同源）。
                outcome["result"] = outcome.get("result") or "无输出"
                final_detail = ""
                if state == "failed":
                    if outcome.get("exit_code") is not None:
                        final_detail = f"exit_code={outcome['exit_code']}"
                    final_detail += "\n  原因：" + outcome.get("failure_reason", outcome["result"])
                else:
                    final_detail = f"结果：{outcome['result']}"
            else:
                final_detail = f"结果：attempt={attempt} · {outcome['detail']}"
            if failure is not None:
                if phase == "tool":
                    final_detail = "\n  原因：" + compact_tail(error_reason(failure))
                else:
                    final_detail = f"参数：{call_detail}\n    原因：{error_reason(failure)}"
            level = {"completed": "INFO", "failed": "WARNING", "cancelled": "INFO"}[state]
            action = f"{label} {duration(elapsed)}"
            if phase == "tool":
                action = f"{label}，耗时{duration(elapsed).replace(' ', '')}"
            self.log(
                action,
                final_detail,
                level=level,
                phase=phase,
                name=name,
                call_id=call_id,
                parent_call_id=parent_call_id,
                exception=failure,
            )
            writer({
                **event,
                "state": state,
                "elapsed_ms": elapsed,
                "result": outcome.get("result", ""),
            })
            if phase == "tool":
                message = outcome.get("message") or ToolMessage(
                    content=outcome["result"],
                    name=name,
                    tool_call_id=call_id,
                    status="error",
                )
                message = message.model_copy(
                    update={
                        "additional_kwargs": {
                            **message.additional_kwargs,
                            "agent": self.agent_name,
                            "parent_call_id": parent_call_id,
                            "elapsed_ms": elapsed,
                            "state": state,
                        }
                    }
                )
                self.result.transcript.append(message)


class ToolTraceMiddleware(AgentMiddleware):
    """外层工具调用观测器：覆盖所有预检拦截、异常转换与结果落盘。"""

    def __init__(
        self,
        agent_name: str,
        *,
        result: RunResult,
        principal: ChatPrincipal,
    ) -> None:
        """初始化工具生命周期记录器。"""
        self._trace = _TraceEmitter(agent_name, result=result, principal=principal)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """记录参数预览、耗时与终态，并将工具回执写入轨迹。"""
        call = request.tool_call
        assert call["id"] is not None
        self._trace.result.tool_calls.append(call["name"])
        args = preview_args(call["name"], call["args"])
        if call["name"] == "write_file" and isinstance(call["args"].get("content"), str):
            args["characters"] = len(call["args"]["content"])
            args["bytes"] = len(call["args"]["content"].encode("utf-8"))
        async with self._trace.observe(
            phase="tool",
            name=call["name"],
            call_id=call["id"],
            detail="args=" + format_tool_args(call["args"]),
            args=args,
        ) as outcome:
            result = await handler(request)
            messages: list[BaseMessage] = []
            todos = None
            if isinstance(result, ToolMessage):
                messages = [result]
            else:
                updates = (
                    result.update.items()
                    if isinstance(result.update, dict)
                    else result.update or ()
                )
                for key, value in updates:
                    if key == "messages":
                        single = isinstance(value, (BaseMessage, dict))
                        messages.extend(convert_to_messages([value] if single else value))
                    elif key == "todos":
                        todos = value
            for message in messages:
                if not isinstance(message, ToolMessage) or message.tool_call_id != call["id"]:
                    continue
                outcome["message"] = message
                text = extract_message_text(message.content) or "无输出"
                if call["name"] == "execute" and text == "<no output>":
                    text = "无输出"
                failed = message.status == "error"
                exit_code = None
                if call["name"] == "execute" and isinstance(message.artifact, dict):
                    exit_code = message.artifact.get("exit_code")
                    failed = failed or exit_code not in (None, 0)
                if failed:
                    outcome["state"] = "failed"
                    outcome["failure_reason"] = compact_tail(redact_log(text), 300)
                    outcome["exit_code"] = exit_code
                if failed and call["name"] == "execute":
                    flat = " ".join(text.split())
                    excerpt = flat if len(flat) <= 300 else flat[:150] + " … " + flat[-150:]
                    code = exit_code if exit_code is not None else "未提供"
                    summary = f"exit_code={code} · {excerpt}"
                else:
                    summary = compact_tail(text, 300)
                outcome["result"] = summary
            if isinstance(todos, list) and outcome["state"] == "completed":
                outcome["result"] = f"任务计划已更新，共 {len(todos)} 项"
                if todos != call["args"].get("todos"):
                    cleaned = preview_args("write_todos", {"todos": todos})
                    outcome["result"] += " · " + compact(format_todos(cleaned["todos"]), 200)
            return result


class ModelTraceMiddleware(AgentMiddleware):
    """统一准备模型请求、校验响应并记录单次调用的延迟、上下文与 usage。"""

    def __init__(
        self,
        agent_name: str,
        *,
        result: RunResult,
        principal: ChatPrincipal,
        cfg: AppSettings,
    ) -> None:
        """初始化模型生命周期记录器。"""
        self.agent_name = agent_name
        self.principal = principal
        self.cfg = cfg
        self._trace = _TraceEmitter(agent_name, result=result, principal=principal)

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
        """在重试内层完成请求转换、响应校验与单次物理调用观测。"""
        model_info = model_details(request.model) + f" · max_attempts={self.cfg.agent.execution.model_retries + 1}"
        call_id = uuid4().hex
        async with self._trace.observe(
            phase="model",
            name="model",
            call_id=call_id,
            detail=model_info,
        ) as outcome:
            raw_messages = request.messages
            has_images = has_image_inputs(raw_messages)
            capability = resolve_image_capability(request.model, self.cfg.agent.llm) if has_images else "unknown"
            already_acted = has_current_turn_tools(raw_messages) if has_images else False
            probing = has_images and capability == "unknown" and not already_acted
            allow_images = has_images and (capability == "supported" or probing)

            messages = (
                await prepare_model_messages(
                    raw_messages,
                    workspace_root=self.principal.workspace_dir,
                    cfg=self.cfg,
                    allow_images=allow_images,
                )
                if has_images
                else raw_messages
            )
            request = request.override(messages=messages)
            emit_context_metrics(
                self.agent_name,
                request.messages,
                call_id=call_id,
                system_message=request.system_message,
                tools=request.tools,
                attempt=outcome["attempt"],
            )
            first = FirstOutputCallback()
            config = get_config()
            callbacks = get_async_callback_manager_for_config(config)
            callbacks.add_handler(first)

            # 直接通过 ContextVar 挂载本轮 FirstOutputCallback，避免每次模型调用额外创建子 Task。
            token = var_child_runnable_config.set(patch_config(config, callbacks=callbacks))
            try:
                try:
                    response = await handler(request)
                except Exception as exc:
                    if (
                        probing
                        and getattr(exc, "chunks_received", 0) == 0
                        and is_unsupported_image_error(exc)
                    ):
                        set_image_capability(self.cfg.agent.llm, "unsupported")
                        self._trace.log(
                            "模型端点不支持原生图片模态，已缓存能力状态并改用附件引用与视觉工具",
                            f"model={self.cfg.agent.llm.model}",
                            level="INFO",
                            phase="model",
                            call_id=call_id,
                        )
                        fallback_messages = await prepare_model_messages(
                            raw_messages,
                            workspace_root=self.principal.workspace_dir,
                            cfg=self.cfg,
                            allow_images=False,
                        )
                        request = request.override(messages=fallback_messages)
                        probing = False
                        response = await handler(request)
                    else:
                        raise
                if probing:
                    set_image_capability(self.cfg.agent.llm, "supported")
                for message in response.result:
                    if not isinstance(message, AIMessage):
                        continue
                    try:
                        validate_model_response(message)
                    except Exception as exc:
                        if message.usage_metadata is not None:
                            exc.usage_metadata = message.usage_metadata
                        raise
            except Exception as exc:
                emit_usage_metrics(
                    self.agent_name,
                    getattr(exc, "usage_metadata", None),
                    call_id=call_id,
                )
                raise
            finally:
                var_child_runnable_config.reset(token)

            details = [
                f"首包={first.elapsed_ms}ms"
                if first.elapsed_ms is not None
                else "首包=未提供"
            ]
            parent_call_id = config.get("metadata", {}).get("lc_subagent_tool_call_id")
            for message in response.result:
                if not isinstance(message, AIMessage):
                    continue
                emit_usage_metrics(self.agent_name, message.usage_metadata, call_id=call_id)
                self._trace.result.transcript.append(
                    message.model_copy(
                        update={
                            "additional_kwargs": {
                                **message.additional_kwargs,
                                "agent": self.agent_name,
                                "parent_call_id": parent_call_id,
                            }
                        }
                    )
                )
                details.append(model_result(message))
            outcome["detail"] = " · ".join(details)
            return response
