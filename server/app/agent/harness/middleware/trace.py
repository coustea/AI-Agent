"""记录 Agent、模型和工具的生命周期与调用关系。"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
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

from app.agent.harness.context.messages import (
    compact_tool_args,
    extract_message_text,
    extract_reasoning_text,
    redact_data_url,
)
from app.agent.harness.metrics import FINAL_INPUT_ESTIMATE, emit_context_metrics, emit_usage_metrics
from app.agent.runtime.contracts import ChatPrincipal
from app.core.logger import CURRENT_CALL_ID, error_reason, log_exception, redact_log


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
            detail = "前台命令已终止" if phase == "tool" and name == "execute" else "调用已取消"
            outcome.update(state="cancelled", result=detail)
            raise
        except Exception as exc:
            failure = exc
            reason = compact_tail(redact_log(error_reason(exc)))
            outcome.update(state="failed", result=f"{detail} · {reason}" if phase == "model" else reason)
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
        args = compact_tool_args(call["args"], text_limit=None if call["name"] == "write_todos" else 300)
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
                messages = [result]
            else:
                updates = dict(result.update or ())
                if "messages" in updates:
                    value = updates["messages"]
                    messages = convert_to_messages([value] if isinstance(value, (BaseMessage, dict)) else value)
                todos = updates.get("todos")
            for message in messages:
                if not isinstance(message, ToolMessage) or message.tool_call_id != call["id"]:
                    continue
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
    """记录最终模型请求的上下文、用量和耗时。"""

    def __init__(
        self,
        agent_name: str,
        *,
        principal: ChatPrincipal,
    ) -> None:
        """初始化模型生命周期记录器。"""
        self.agent_name = agent_name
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
        """记录每次物理调用的最终输入估值、响应和真实用量。"""
        call_id = uuid4().hex
        model = request.model
        detail = f"model={getattr(model, 'model_name', None) or model.get_name()}"
        timeout = getattr(model, "request_timeout", None)
        if timeout is not None:
            detail += f" timeout={timeout}"
        async with self._trace.observe(
            phase="model", name="model", call_id=call_id, detail=detail,
        ) as outcome:
            estimate = FINAL_INPUT_ESTIMATE.get()
            if estimate is None:
                raise RuntimeError("ModelTraceMiddleware 必须在模型输入定稿之后装配")
            breakdown, details = estimate
            emit_context_metrics(
                self.agent_name, breakdown, call_id=call_id,
                attempt=outcome["attempt"], details=details,
            )
            try:
                response = await handler(request)
            except Exception as exc:
                emit_usage_metrics(self.agent_name, getattr(exc, "usage_metadata", None), call_id=call_id)
                raise

            summaries: list[str] = []
            messages = [message for message in response.result if isinstance(message, AIMessage)]
            for message in messages:
                emit_usage_metrics(self.agent_name, message.usage_metadata, call_id=call_id)
                summaries.append(model_result(message))
            if self.agent_name == "tutor" and messages:
                # 完整回复只在图内对齐流式分片，前端由 stream_graph 发出所需文本。
                message = messages[-1]
                get_stream_writer()({
                    "type": "model_response", "call_id": call_id,
                    "text": extract_message_text(message.content),
                    "reasoning": extract_reasoning_text(message),
                })
            outcome["detail"] = " · ".join(summaries)
            return response
