"""记录 Agent、模型和工具的生命周期与调用关系。"""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from langchain.agents.middleware.types import (
    AgentMiddleware,
    AgentState,
    ModelRequest,
    ModelResponse,
    ToolCallRequest,
)
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    ToolMessage,
    convert_to_messages,
)
from langgraph.config import get_config, get_stream_writer
from langgraph.errors import GraphBubbleUp
from langgraph.runtime import Runtime
from langgraph.types import Command
from loguru import logger

from app.chat.messages import (
    TURN_IMAGE_STATE,
    extract_message_text,
    prepare_model_messages,
    preview_args,
    redact_data_url,
)
from app.chat.attachments.storage import write_atomic
from app.chat.middleware.tokens import emit_context_metrics, emit_usage_metrics
from app.chat.model import validate_model_response
from app.chat.schemas import RunResult
from app.chat.workspace import ChatPrincipal, safe_join
from app.config import AppSettings
from app.logger import CURRENT_CALL_ID, error_reason, log_exception, redact_log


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
    """将工具参数整理为脱敏日志摘要。"""
    return compact(redact_log(json.dumps(args, ensure_ascii=False, default=str)), 300)


async def store_tool_media[MessageT: BaseMessage](
    message: MessageT, workspace_dir: Path,
) -> MessageT:
    """将外部工具的内联媒体保存为会话文件，图状态仅保留路径。"""
    content = message.content
    if isinstance(content, list):
        blocks: list[str | dict[str, Any]] = []
        for block in content:
            if (not isinstance(block, dict) or block.get("type") not in {"image", "file"}
                    or block.get("extras", {}).get("stored")):
                blocks.append(block)
                continue
            mime = block.get("mime_type") or "application/octet-stream"
            if "base64" in block:
                extension = mimetypes.guess_extension(mime) or ".bin"
                stored = f".temp/tool-media/{uuid4().hex}{extension}"
                await asyncio.to_thread(
                    write_atomic, safe_join(workspace_dir, stored),
                    base64.b64decode(block["base64"]),
                )
                url = "/" + stored
            else:
                stored = url = block["url"]
            ref = {"stored": stored, "filename": Path(stored).name,
                   "kind": block["type"], "mime": mime}
            if block["type"] == "image":
                blocks.append({"type": "image", "url": url, "mime_type": mime, "extras": ref})
            else:
                blocks.append({"type": "text", "text": f"工具文件：{url}", "extras": ref})
        content = blocks
    updates: dict[str, Any] = {"content": content}
    if (isinstance(message, ToolMessage) and isinstance(message.artifact, dict)
            and "structured_content" in message.artifact):
        # MCP artifact 不参与推理或界面展示，不重复保存可能含二进制的原始回执。
        updates["artifact"] = None
    return message.model_copy(update=updates)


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
    return f"{elapsed_ms / 1000:.1f} s"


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
        message = f"{name} {action}" if phase == "tool" else action
        if detail:
            message += " · " + detail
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
        self.log("开始", detail, phase=phase, name=name, call_id=call_id, parent_call_id=parent_call_id)
        writer({**event, "state": "running", "elapsed_ms": 0, **({"args": args} if args is not None else {})})

        token = CURRENT_CALL_ID.set(call_id)
        try:
            yield outcome
        except (asyncio.CancelledError, GraphBubbleUp):
            detail = "已停止等待，本地命令可能仍在运行" if phase == "tool" and name == "execute" else "调用已取消"
            outcome.update(state="cancelled", result=detail)
            raise
        except Exception as exc:
            failure = exc
            outcome.update(state="failed", result=compact_tail(redact_log(error_reason(exc))))
            raise
        finally:
            CURRENT_CALL_ID.reset(token)
            elapsed = int((time.perf_counter() - start) * 1000)
            state = outcome["state"]
            label = {"completed": "完成", "failed": "失败", "cancelled": "已取消"}[state]
            if phase == "tool":
                outcome["result"] = outcome.get("result") or "无输出"
            self.log(
                f"{label} {duration(elapsed)}",
                outcome.get("result") or outcome["detail"],
                level="WARNING" if state == "failed" else "INFO",
                phase=phase, name=name, call_id=call_id,
                parent_call_id=parent_call_id, exception=failure,
            )
            writer({**event, "state": state, "elapsed_ms": elapsed, "result": outcome.get("result", "")})
            if phase == "tool":
                message = outcome.get("message")
                if message is None:
                    message = ToolMessage(
                        content=outcome["result"], name=name, tool_call_id=call_id,
                        status="error",
                    )
                self.result.transcript.append(message.model_copy(update={
                    "additional_kwargs": {
                        **message.additional_kwargs,
                        "agent": self.agent_name, "parent_call_id": parent_call_id,
                        "elapsed_ms": elapsed, "state": state,
                    }
                }))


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
            detail="args=" + format_tool_args(args),
            args=args,
        ) as outcome:
            result = await handler(request)
            messages: list[BaseMessage] = []
            todos = None
            if isinstance(result, ToolMessage):
                result = await store_tool_media(result, self._trace.principal.workspace_dir)
                messages = [result]
            else:
                updates = dict(result.update or ())
                if "messages" in updates:
                    value = updates["messages"]
                    single = isinstance(value, (BaseMessage, dict))
                    messages = [
                        await store_tool_media(message, self._trace.principal.workspace_dir)
                        for message in convert_to_messages([value] if single else value)
                    ]
                    updates["messages"] = messages
                    result = replace(result, update=updates)
                todos = updates.get("todos")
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
                summary = compact_tail(redact_log(text), 300)
                if exit_code is not None and failed:
                    summary = f"exit_code={exit_code} · {summary}"
                outcome["result"] = summary
            if isinstance(todos, list) and outcome["state"] == "completed":
                outcome["result"] = f"任务计划已更新，共 {len(todos)} 项"
            return result


class ModelTraceMiddleware(AgentMiddleware):
    """准备模型请求、校验响应并记录上下文、用量和耗时。"""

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
        """每次物理调用仅准备一次消息、统计一次上下文，不探测或重放图片请求。"""
        call_id = uuid4().hex
        async with self._trace.observe(
            phase="model", name="model", call_id=call_id,
            detail=f"model={self.cfg.agent.llm.model}",
        ) as outcome:
            messages = await prepare_model_messages(
                request.messages,
                workspace_root=self.principal.workspace_dir,
                cfg=self.cfg,
                allow_images=self.cfg.agent.llm.image_inputs,
                input_images=(image_state.input_images
                              if self.agent_name == "tutor" and (image_state := TURN_IMAGE_STATE.get())
                              else ()),
            )
            if messages is not request.messages:
                request = request.override(messages=messages)
            emit_context_metrics(
                self.agent_name, request.messages, call_id=call_id,
                system_message=request.system_message, tools=request.tools,
                attempt=outcome["attempt"],
            )
            try:
                response = await handler(request)
            except Exception as exc:
                emit_usage_metrics(self.agent_name, getattr(exc, "usage_metadata", None), call_id=call_id)
                raise

            parent_call_id = get_config().get("metadata", {}).get("lc_subagent_tool_call_id")
            details = []
            messages = [message for message in response.result if isinstance(message, AIMessage)]
            for message in messages:
                emit_usage_metrics(self.agent_name, message.usage_metadata, call_id=call_id)
                validate_model_response(message)
            for message in messages:
                self._trace.result.transcript.append(message.model_copy(update={
                    "additional_kwargs": {
                        **message.additional_kwargs, "agent": self.agent_name,
                        "parent_call_id": parent_call_id,
                    }
                }))
                details.append(model_result(message))
            outcome["detail"] = " · ".join(details)
            return response
