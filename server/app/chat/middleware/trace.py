"""统一记录调用日志和进度，每次调用仅创建一个等待通知任务。"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from decimal import ROUND_HALF_UP, Decimal
from functools import partial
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
    HumanMessage,
    ToolMessage,
    convert_to_messages,
)
from langchain_core.outputs import ChatGenerationChunk, GenerationChunk
from langchain_core.runnables.config import (
    get_async_callback_manager_for_config,
    patch_config,
    set_config_context,
)
from langgraph.config import get_config, get_stream_writer
from langgraph.errors import GraphBubbleUp
from langgraph.runtime import Runtime
from langgraph.types import Command
from loguru import logger

from app.chat.messages import extract_message_text, extract_reasoning_text, preview_args
from app.chat.model import ReasoningChatOpenAI, validate_model_response
from app.chat.schemas import RunResult
from app.chat.workspace import ChatPrincipal
from app.logger import error_reason

WAIT_INTERVAL = 15.0
MAX_DETAIL = 600


class FirstOutputCallback(AsyncCallbackHandler):
    """使用原生流回调观测首次有效正文、思考或工具参数，不保留正文。"""

    def __init__(self) -> None:
        """记录单次请求的起点。"""
        self.started = time.perf_counter()
        self.elapsed_ms: int | None = None
        self.chunks = 0
        self.last_chunk: float | None = None

    async def on_llm_new_token(
        self, token: str | list[str | dict[str, Any]],
        *, chunk: ChatGenerationChunk | GenerationChunk | None = None, **kwargs: Any,
    ) -> None:
        """忽略空协议帧，在首个有效分片到达时记录延迟。"""
        self.chunks += 1
        self.last_chunk = time.perf_counter()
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
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + f"…（+{len(text) - limit} 字符）"


def compact_tail(text: str, limit: int = 300) -> str:
    """按行折叠为单行摘要，超长时保留前三行与末尾两行，避免真实错误被截掉。"""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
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
    """汇总单行的 Token、缓存命中、结束原因与工具调用，不输出正文。"""
    usage = message.usage_metadata or {}
    tokens = "/".join(
        str(usage.get(key)) if usage.get(key) is not None else "-"
        for key in ("input_tokens", "output_tokens", "total_tokens")
    )
    details = usage.get("input_token_details")
    cached = None
    if isinstance(details, dict):
        cached = details.get("cache_read") or details.get("cached_tokens")
    parts = [
        f"tokens={tokens}",
        f"cached={cached if cached is not None else '-'}",
        f"finish={message.response_metadata.get('finish_reason', '未提供')}",
    ]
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
    # 与前端 toFixed(1) 一样，对实际浮点值取最近值，中点向上而非 Python 的偶数舍入。
    seconds = Decimal.from_float(elapsed_ms / 1000).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return f"{seconds} s"


def log(
    action: str,
    detail: str = "",
    *,
    agent_name: str = "",
    level: str = "INFO",
    principal: ChatPrincipal | None = None,
    phase: str = "",
    name: str = "",
    call_id: str = "",
    parent_call_id: str | None = None,
) -> None:
    """绑定会话与调用标签，输出单行事件日志。"""
    if phase == "model":
        label = "模型"
    elif phase == "tool":
        label = name
    else:
        label = ""
    logger.bind(
        agent_trace=True,
        agent_name=agent_name,
        call_label=label,
        action=action,
        call_id=call_id,
        parent_call_id=parent_call_id,
        **(
            {"user_id": principal.user_id, "conversation_id": principal.conversation_id}
            if principal
            else {}
        ),
    ).log(
        level, "{}{}",
        f"call={call_id} parent={parent_call_id or '-'} · " if call_id else "",
        compact(detail, MAX_DETAIL) if detail else "",
    )


class TraceMiddleware(AgentMiddleware):
    """观测模型和工具的完整生命周期，运行数据仅保存在当前调用内。"""

    def __init__(
        self,
        agent_name: str,
        *,
        result: RunResult,
        principal: ChatPrincipal,
    ) -> None:
        """保存用于区分主代理和子代理的固定名称。"""
        self.agent_name = agent_name
        self.result = result
        self.log = partial(log, agent_name=agent_name, principal=principal)
        self._model_attempts: dict[tuple[Any, ...], int] = {}

    async def abefore_agent(self, state: AgentState, runtime: Runtime) -> None:
        """记录当前 Agent 输入的短预览。

        Args:
            state: 本次 Agent 的输入状态。
            runtime: 框架注入的运行上下文。
        """
        if self.agent_name == "tutor":
            self.started = time.perf_counter()
        messages = state["messages"]
        if messages and isinstance(messages[-1], HumanMessage):
            self.log("用户输入", f"内容：{compact(messages[-1].content, 160)}")

    async def aafter_agent(self, state: AgentState, runtime: Runtime) -> None:
        """在主代理收尾时从现有调用记录汇总文件轮次、工具耗时及整轮耗时。"""
        if self.agent_name != "tutor":
            return
        writes = [
            message for message in self.result.transcript
            if isinstance(message, ToolMessage) and message.name in {"write_file", "append_file"}
        ]
        if writes:
            failed = sum(message.status == "error" for message in writes)
            elapsed = int((time.perf_counter() - self.started) * 1000)
            tool_ms = sum(message.additional_kwargs.get("elapsed_ms", 0) for message in writes)
            self.log(
                "文件编写统计",
                f"调用轮次={len(writes)} · 成功={len(writes) - failed} · 失败={failed}"
                f" · 工具耗时={tool_ms}ms · 本轮耗时={elapsed}ms",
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
        """为一次调用统一计时、发送进度并清理唯一的等待任务。

        Args:
            phase: 模型或工具阶段。
            name: 模型或工具名称。
            call_id: 本次调用的独立标识。
            detail: 模型说明或共用参数预览的日志排版。
            args: 日志与进度共用的结构化参数预览，不从日志文本反向解析。

        Yields:
            当前作用域的结束状态及结果预览，由调用入口填充。

        Raises:
            BaseException: 原调用异常继续传播，包括超时、取消和图控制流信号。
        """
        start = time.perf_counter()
        writer = get_stream_writer()
        metadata = get_config().get("metadata", {})
        call_log = partial(
            self.log, call_id=call_id,
            parent_call_id=metadata.get("lc_subagent_tool_call_id"),
        )
        attempt = None
        if phase == "model":
            step = (
                metadata.get("lc_subagent_tool_call_id"),
                metadata.get("langgraph_checkpoint_ns"), metadata.get("langgraph_step"), name,
            )
            attempt = self._model_attempts.get(step, 0) + 1
            self._model_attempts[step] = attempt
        event = {
            "type": "progress",
            "agent": self.agent_name,
            "call_id": call_id,
            "phase": phase,
            "name": name,
            "parent_call_id": metadata.get("lc_subagent_tool_call_id"),
            "step": metadata.get("langgraph_step"),
            **({"attempt": attempt} if attempt is not None else {}),
        }
        outcome: dict[str, Any] = {"state": "completed", "detail": "", "attempt": attempt}
        call_detail = f"attempt={attempt} · {detail}" if attempt is not None else detail
        call_log("开始", f"参数：{call_detail}" if call_detail else "参数：无", phase=phase, name=name)
        writer(
            {
                **event,
                "state": "running",
                "elapsed_ms": 0,
                **({"args": args} if args is not None else {}),
            }
        )

        async def report_wait() -> None:
            """用同一个定时任务同时写等待日志和进度。"""
            while True:
                await asyncio.sleep(WAIT_INTERVAL)
                elapsed = int((time.perf_counter() - start) * 1000)
                first = outcome.get("stream")
                state = "等待模型首包" if phase == "model" else "工具执行中"
                if first is not None and first.last_chunk is not None:
                    idle = time.perf_counter() - first.last_chunk
                    state = f"{'生成中' if idle < WAIT_INTERVAL else '流式停滞'} chunks={first.chunks} idle={idle:.1f}s"
                call_log(f"{state} {duration(elapsed)}", phase=phase, name=name)
                writer(
                    {
                        **event,
                        "state": "running",
                        "elapsed_ms": elapsed,
                    }
                )

        reporter = asyncio.create_task(report_wait())
        try:
            yield outcome
        except (asyncio.CancelledError, GraphBubbleUp):
            outcome["state"] = "cancelled"
            raise
        except Exception as exc:
            # 只观测并原样抛出，不能把未知异常转换成成功或可恢复结果。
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
            reporter.cancel()
            try:
                await reporter
            except asyncio.CancelledError:
                pass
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
            call_log(
                f"{label} {duration(elapsed)}",
                final_detail,
                level=level,
                phase=phase,
                name=name,
            )
            writer(
                {
                    **event,
                    "state": state,
                    "elapsed_ms": elapsed,
                    "result": outcome.get("result", ""),
                }
            )
            if phase == "tool":
                message = outcome.get("message") or ToolMessage(
                    content=outcome["result"], name=name, tool_call_id=call_id, status="error"
                )
                message = message.model_copy(
                    update={
                        "additional_kwargs": {
                            **message.additional_kwargs,
                            "agent": self.agent_name,
                            "parent_call_id": event["parent_call_id"],
                            "elapsed_ms": elapsed,
                            "state": state,
                        }
                    }
                )
                self.result.transcript.append(message)

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """记录模型生命周期与日志摘要，返回框架归一化的原始响应。

        Args:
            request: 当前模型请求。
            handler: 框架提供的下游调用入口。

        Returns:
            原始模型响应，相关 Command 继续由框架合并。
        """
        model_info = model_details(request.model)
        call_id = uuid4().hex
        async with self.observe(
            phase="model", name="model", call_id=call_id, detail=model_info
        ) as outcome:
            first = FirstOutputCallback()
            outcome["stream"] = first
            config = get_config()
            callbacks = get_async_callback_manager_for_config(config)
            callbacks.add_handler(first)

            # 子任务显式继承附加回调和 call_id；共享模型客户端上不保存本轮观测状态。
            with set_config_context({
                **patch_config(config, callbacks=callbacks),
                "metadata": {**config.get("metadata", {}), "model_call_id": call_id,
                             "model_attempt": outcome["attempt"]},
            }) as context:
                response = await asyncio.create_task(handler(request), context=context)
            details = [
                f"首包={first.elapsed_ms}ms"
                if first.elapsed_ms is not None
                else "首包=未提供"
            ]
            parent_call_id = get_config().get("metadata", {}).get("lc_subagent_tool_call_id")
            for message in response.result:
                if not isinstance(message, AIMessage):
                    continue
                # TokenMiddleware 已采集 usage；在记录成功及执行工具之前拒绝残缺响应。
                validate_model_response(message)
                self.result.transcript.append(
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

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """记录与前端一致的参数和结果，识别工具错误并保持原始返回值。

        Args:
            request: 工具调用及真实参数。
            handler: 后续异常转换、预检及工具执行入口。

        Returns:
            原始工具结果及其状态更新。
        """
        call = request.tool_call
        assert call["id"] is not None
        self.result.tool_calls.append(call["name"])
        # 执行仍使用原始 request；只生成一份供日志和前端共用的展示参数。
        args = preview_args(call["name"], call["args"])
        if call["name"] in {"write_file", "append_file"} and isinstance(call["args"].get("content"), str):
            args["characters"] = len(call["args"]["content"])
            args["bytes"] = len(call["args"]["content"].encode("utf-8"))
        fields = []
        for key, value in args.items():
            if call["name"] == "write_todos" and key == "todos" and isinstance(value, list):
                text = compact(format_todos(value), 200)
            else:
                text = compact(value, 200)
            fields.append(f"{key}={text}")
        async with self.observe(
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
                    excerpt = (
                        flat if len(flat) <= 300 else flat[:150] + " … " + flat[-150:]
                    )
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
