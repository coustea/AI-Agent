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

from app.chat.messages import extract_message_text, extract_reasoning_text, preview_args, redact_data_url
from app.chat.middleware.tokens import emit_context_metrics, emit_usage_metrics
from app.chat.model import ReasoningChatOpenAI, validate_model_response
from app.chat.schemas import RunResult
from app.chat.workspace import ChatPrincipal
from app.logger import error_reason

MAX_DETAIL = 600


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
    """显示模型名称，并区分 HTTP、整次请求及分片等待的时限。"""
    fields = model.model_dump(include={"model_name", "request_timeout"})
    name = fields.get("model_name") or type(model).__name__
    timeout = fields.get("request_timeout")
    if isinstance(timeout, (int, float)):
        timeout = f"{timeout:g}s"
    detail = f"model={name} · http_timeout={timeout if timeout is not None else '未提供'}"
    if isinstance(model, ReasoningChatOpenAI):
        detail += (
            f" · total_timeout={model.total_timeout:g}s"
            f" · stream_chunk_timeout={model.stream_chunk_timeout}s"
        )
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
    ) -> None:
        """绑定会话与调用标签，输出单行结构化事件日志。"""
        if phase == "model":
            label = "模型"
        elif phase == "tool":
            label = name
        else:
            label = ""
        logger.bind(
            agent_trace=True,
            agent_name=self.agent_name,
            call_label=label,
            action=action,
            call_id=call_id,
            parent_call_id=parent_call_id,
            user_id=self.principal.user_id,
            conversation_id=self.principal.conversation_id,
        ).log(
            level,
            "{}{}",
            f"call={call_id} parent={parent_call_id or '-'} · " if call_id else "",
            compact(detail, MAX_DETAIL) if detail else "",
        )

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
        call_detail = f"attempt={attempt} · {detail}" if attempt is not None else detail
        self.log(
            "开始",
            f"参数：{call_detail}" if call_detail else "参数：无",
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

        try:
            yield outcome
        except (asyncio.CancelledError, GraphBubbleUp):
            outcome["state"] = "cancelled"
            raise
        except Exception as exc:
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
            state = outcome["state"]
            label = {"completed": "完成", "failed": "失败", "cancelled": "已取消"}[state]
            elapsed = int((time.perf_counter() - start) * 1000)
            if state == "cancelled":
                outcome["result"] = "原因：收到取消信号，调用已停止；具体取消来源由上层记录"
                final_detail = "原因：收到取消信号，调用已停止"
            elif phase == "tool":
                outcome["result"] = outcome.get("result") or "无输出"
                final_detail = f"结果：{outcome['result']}"
            else:
                final_detail = f"结果：attempt={attempt} · {outcome['detail']}"
            level = {"completed": "INFO", "failed": "ERROR", "cancelled": "WARNING"}[state]
            self.log(
                f"{label} {duration(elapsed)}",
                final_detail,
                level=level,
                phase=phase,
                name=name,
                call_id=call_id,
                parent_call_id=parent_call_id,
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
        if call["name"] in {"write_file", "append_file"} and isinstance(call["args"].get("content"), str):
            args["characters"] = len(call["args"]["content"])
            args["bytes"] = len(call["args"]["content"].encode("utf-8"))
        fields: list[str] = []
        for key, value in args.items():
            if call["name"] == "write_todos" and key == "todos" and isinstance(value, list):
                text = compact(format_todos(value), 200)
            else:
                text = compact(value, 200)
            fields.append(f"{key}={text}")

        async with self._trace.observe(
            phase="tool",
            name=call["name"],
            call_id=call["id"],
            detail=" · ".join(fields),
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
                if failed:
                    outcome["state"] = "failed"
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
    """内层模型调用观测器：统计单次物理请求的延迟、上下文分类与真实 usage。"""

    def __init__(
        self,
        agent_name: str,
        *,
        result: RunResult,
        principal: ChatPrincipal,
    ) -> None:
        """初始化模型生命周期记录器。"""
        self.agent_name = agent_name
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
        """在重试内层观测单次物理模型请求、首包延迟与真实 Token 消耗。"""
        model_info = model_details(request.model)
        call_id = uuid4().hex
        async with self._trace.observe(
            phase="model",
            name="model",
            call_id=call_id,
            detail=model_info,
        ) as outcome:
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
                response = await handler(request)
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


class ModelProtocolMiddleware(AgentMiddleware):
    """在执行工具前拒绝截断或残缺的模型工具调用，并保留异常上的 usage 统计。"""

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """校验模型响应协议完整性；若截断或损坏则附带 usage 后抛出异常。"""
        response = await handler(request)
        for message in response.result:
            if not isinstance(message, AIMessage):
                continue
            try:
                validate_model_response(message)
            except Exception as exc:
                if message.usage_metadata is not None and not hasattr(exc, "usage_metadata"):
                    setattr(exc, "usage_metadata", message.usage_metadata)
                raise
        return response
