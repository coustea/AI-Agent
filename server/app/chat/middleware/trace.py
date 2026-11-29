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
from app.chat.middleware.tool_result import normalize_tool_result
from app.chat.schemas import RunResult
from app.chat.workspace import ChatPrincipal
from app.logger import error_reason

WAIT_INTERVAL = 15.0
TOOL_NAMES = {
    "execute": "运行命令",
    "read_file": "读取文件",
    "write_file": "创建文件",
    "append_file": "追加文件",
    "edit_file": "编辑文件",
    "ls": "浏览目录",
    "glob": "匹配文件",
    "grep": "检索内容",
    "write_todos": "更新计划",
    "web_search": "联网搜索",
    "task": "委派子代理",
}


class FirstOutputCallback(AsyncCallbackHandler):
    """使用原生流回调观测首次有效正文、思考或工具参数，不保留正文。"""

    def __init__(self) -> None:
        """记录单次请求的起点。"""
        self.started = time.perf_counter()
        self.elapsed_ms: int | None = None

    async def on_llm_new_token(
        self, token: str | list[str | dict[str, Any]],
        *, chunk: ChatGenerationChunk | GenerationChunk | None = None, **kwargs: Any,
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


def preview(
    value: Any,
    limit: int = 300,
    *,
    lines: int = 6,
    tail: bool = False,
) -> str:
    """生成原始内容的有界多行预览，截断时标注原文长度。

    Args:
        value: 原始文本或可序列化参数。
        limit: 最多展示的正文字符数。
        lines: 最多展示的正文行数。
        tail: 是否展示末尾，供长错误输出使用。

    Returns:
        保留换行、必要时附带截断说明的文本。
    """
    text = (
        value
        if isinstance(value, str)
        else json.dumps(value, ensure_ascii=False, indent=2, default=str)
    )
    parts = text.splitlines()
    excerpt = "\n".join(parts[-lines:] if tail else parts[:lines])
    excerpt = excerpt[-limit:] if tail else excerpt[:limit]
    if len(excerpt) < len(text):
        note = f"…（原文 {len(text):,} 字符，预览已截断）"
        return note + "\n" + excerpt if tail else excerpt + "\n" + note
    return excerpt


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
            lines.append(preview(todo))
    return "\n".join(lines) or "（无任务）"


def indent(text: str, spaces: int = 6) -> str:
    """为多行参数与结果统一增加缩进。"""
    return "\n".join(" " * spaces + line for line in text.splitlines())


def model_details(model: BaseChatModel) -> str:
    """展示实际模型名称及请求超时配置，不将配置值当作已发生的耗时。"""
    fields = model.model_dump(include={"model_name", "request_timeout"})
    name = fields.get("model_name") or type(model).__name__
    timeout = fields.get("request_timeout")
    if isinstance(timeout, (int, float)):
        timeout = f"{timeout:g} 秒"
    return f"    模型：{name}\n    请求超时配置：{timeout if timeout is not None else '未提供'}"


def model_result(message: AIMessage) -> str:
    """汇总真实 Token、工具名称及适量正文预览，主模型与摘要共用。"""
    usage = message.usage_metadata or {}
    tokens = [
        f"{label} {usage[key]:,}" if usage.get(key) is not None else f"{label} 未提供"
        for key, label in (
            ("input_tokens", "输入"),
            ("output_tokens", "输出"),
            ("total_tokens", "合计"),
        )
    ]
    details = ["    Token：" + " · ".join(tokens)]
    details.append(f"    结束原因：{message.response_metadata.get('finish_reason', '未提供')}")
    if message.tool_calls:
        details.append("    调用工具：" + ", ".join(call["name"] for call in message.tool_calls))
        for call in message.tool_calls:
            details.append(f"    参数字段 {call['name']}：" + ", ".join(sorted(call["args"])))
    for label, text in (
        ("正文", extract_message_text(message.content)),
        ("思考", extract_reasoning_text(message)),
    ):
        if text:
            details.append(f"    {label}：\n" + indent(preview(text)))
    if message.invalid_tool_calls:
        details.append("    无效工具参数：\n" + indent(preview([
            {"name": call.get("name"), "error": call.get("error")}
            for call in message.invalid_tool_calls
        ])))
    return "\n".join(details)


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
) -> None:
    """绑定当前会话和工具展示名称，输出原始内容的多行日志。"""
    logger.bind(
        agent_trace=True,
        agent_name=agent_name,
        action=action,
        phase=phase,
        call_name=f"{TOOL_NAMES[name]} {name}" if phase == "tool" and name in TOOL_NAMES else name,
        **(
            {"user_id": principal.user_id, "conversation_id": principal.conversation_id}
            if principal
            else {}
        ),
    ).log(
        level,
        "{}",
        ("\n" if detail else "") + detail,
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
        self.principal = principal
        self.result = result
        self.log = partial(log, agent_name=agent_name, principal=principal)

    async def abefore_agent(self, state: AgentState, runtime: Runtime) -> None:
        """记录当前 Agent 输入的短预览。

        Args:
            state: 本次 Agent 的输入状态。
            runtime: 框架注入的运行上下文。
        """
        self.started = time.perf_counter()
        messages = state["messages"]
        if messages and isinstance(messages[-1], HumanMessage):
            self.log("用户输入", indent(preview(messages[-1].content)))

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
                f"    调用轮次={len(writes)} 成功={len(writes)-failed} 失败={failed}"
                f" 工具累计耗时={tool_ms}ms 本轮总耗时={elapsed}ms",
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
        event = {
            "type": "progress",
            "agent": self.agent_name,
            "call_id": call_id,
            "phase": phase,
            "name": name,
            "parent_call_id": metadata.get("lc_subagent_tool_call_id"),
            "step": metadata.get("langgraph_step"),
        }
        outcome: dict[str, Any] = {"state": "completed", "detail": ""}
        self.log("进行中", detail, phase=phase, name=name)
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
                self.log(f"等待中 · 已耗时 {duration(elapsed)}", phase=phase, name=name)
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
                detail=(detail + "\n" if detail else "")
                + f"    异常类型：{type(exc).__name__}\n    原因：" + reason,
            )
            if phase == "tool":
                outcome["result"] = preview("原因：" + reason, 800, lines=12)
            raise
        finally:
            reporter.cancel()
            try:
                await reporter
            except asyncio.CancelledError:
                pass
            state = outcome["state"]
            status = {"completed": "已完成", "failed": "失败", "cancelled": "已取消"}[state]
            final_detail = outcome["detail"]
            if state == "cancelled":
                outcome["result"] = "原因：收到取消信号，调用已停止；具体取消来源由上层记录"
                final_detail = "    " + outcome["result"]
            if phase == "tool":
                outcome["result"] = outcome.get("result") or "无输出"
                final_detail = detail + "\n    结果：\n" + indent(outcome["result"])
            elapsed = int((time.perf_counter() - start) * 1000)
            level = {"completed": "INFO", "failed": "ERROR", "cancelled": "WARNING"}[state]
            self.log(
                f"{status} · 耗时 {duration(elapsed)}",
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
        """记录模型生命周期和真实 usage，返回框架归一化的原始响应。

        Args:
            request: 当前模型请求。
            handler: 框架提供的下游调用入口。

        Returns:
            原始模型响应，相关 Command 继续由框架合并。
        """
        model_info = model_details(request.model)
        async with self.observe(
            phase="model", name="model", call_id=uuid4().hex, detail=model_info
        ) as outcome:
            first = FirstOutputCallback()
            config = get_config()
            callbacks = get_async_callback_manager_for_config(config)
            callbacks.add_handler(first)

            async def invoke_model() -> ModelResponse:
                """在原生回调上下文对应的任务中等待下游模型响应。"""
                return await handler(request)

            with set_config_context(patch_config(config, callbacks=callbacks)) as context:
                response = await asyncio.create_task(invoke_model(), context=context)
            details = [model_info]
            details.append(
                f"    首个有效输出：{first.elapsed_ms} ms"
                if first.elapsed_ms is not None else "    首个有效输出：未提供（无有效流分片）"
            )
            parent_call_id = get_config().get("metadata", {}).get("lc_subagent_tool_call_id")
            for message in response.result:
                if not isinstance(message, AIMessage):
                    continue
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
                if message.invalid_tool_calls:
                    outcome["state"] = "failed"
            outcome["detail"] = "\n".join(details)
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
                text = format_todos(value)
            else:
                text = (
                    value
                    if isinstance(value, str)
                    else json.dumps(value, ensure_ascii=False, indent=2)
                )
            fields.append(f"      {key}:\n" + indent(text, 8))
        async with self.observe(
            phase="tool",
            name=call["name"],
            call_id=call["id"],
            detail="    参数：\n" + ("\n".join(fields) or "      无参数"),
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
                message = normalize_tool_result(message)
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
                    if len(text) <= 800 and len(text.splitlines()) <= 12:
                        summary = text
                    else:
                        summary = (
                            preview(text, 400, lines=6)
                            + "\n…\n"
                            + preview(text, 400, lines=6, tail=True)
                        )
                    code = exit_code if exit_code is not None else "未提供"
                    summary = f"exit_code={code}\n{summary}"
                else:
                    summary = preview(text, 800, lines=12)
                outcome["result"] = summary
            if isinstance(todos, list) and outcome["state"] == "completed":
                outcome["result"] = f"任务计划已更新，共 {len(todos)} 项"
                if todos != call["args"].get("todos"):
                    cleaned = preview_args("write_todos", {"todos": todos})
                    outcome["result"] += "\n" + format_todos(cleaned["todos"])
            return result
