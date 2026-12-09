"""准备模型输入及校验模型响应，观测中间件只读取最终请求。"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

from deepagents.backends import CompositeBackend
from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware
from langchain.agents.middleware.types import (
    AgentMiddleware,
    AgentState,
    ExtendedModelResponse,
    ModelRequest,
    ModelResponse,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langgraph.runtime import Runtime
from langgraph.types import Command
from loguru import logger

from app.agent.harness.context.images import (
    CONTENT_REFERENCE,
    TURN_ATTACHMENT_STATE,
    attachment_reference,
    current_agent_scope,
    encode_model_messages,
    has_image_captions,
    materialize_model_text,
)
from app.agent.harness.context.messages import extract_message_text, project_reasoning, strip_reasoning
from app.agent.harness.context.tokens import (
    estimate_context,
    estimate_message_tokens,
    reconcile_message,
    replace_message,
)
from app.agent.harness.metrics import FINAL_INPUT_ESTIMATE, emit_attachment_analysis
from app.agent.runtime.contracts import AttachmentResolver
from app.agent.runtime.model import validate_model_response
from app.core.logger import CURRENT_CALL_ID

_ANALYSIS_FOOTER_RE = re.compile(
    r"\n?<attachment_analyses>([\s\S]*?)</attachment_analyses>\s*$"
)


class ContextInputMiddleware(UnsupportedContentMiddleware):
    """进入图时确定推理范围，每次预算判断前过滤不支持内容并定稿图片身份文本。"""

    def __init__(
        self,
        *,
        allow_images: bool,
        source_id: str,
        resolve_attachment: AttachmentResolver | None = None,
    ) -> None:
        """保存当前模型配置的图片输入能力及会话附件解析器。"""
        self.allow_images = allow_images
        self.source_id = source_id
        self.resolve_attachment = resolve_attachment

    @property
    def name(self) -> str:
        """显式占用框架过滤器位置，防止子智能体在末尾重复追加。"""
        return "UnsupportedContentMiddleware"

    def _is_supported(
        self, block: dict[str, Any], *, model: BaseChatModel, in_tool_message: bool,
    ) -> bool:
        """同时遵守应用的图片开关和模型的内容能力。"""
        if block.get("type") == "image" and not self.allow_images:
            return False
        return super()._is_supported(block, model=model, in_tool_message=in_tool_message)

    def _replace(self, block: dict[str, Any], message: BaseMessage) -> dict[str, Any]:
        """不支持的附件保留可供工具读取的原件引用，结构与 snapshot_messages 保持一致。"""
        ref = block.get("extras")
        if isinstance(ref, dict) and ref.get("stored"):
            clean_ref = {**ref, "content_state": CONTENT_REFERENCE}
            return {"type": "text", "text": attachment_reference(ref), "extras": clean_ref}
        return super()._replace(block, message)

    async def abefore_agent(self, state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
        """在进入图时一次性清理继承历史中的跨轮或异源推理。"""
        original = state.get("messages", [])
        messages = project_reasoning(original, self.source_id)
        changed = [new for old, new in zip(original, messages, strict=True) if new is not old]
        return {"messages": changed} if changed else None

    def _filter_message(self, message: BaseMessage, *, model: BaseChatModel) -> BaseMessage:
        """纯文本直接复用，框架替换附件时只校正这条消息的估值。"""
        if isinstance(message.content, str):
            return message
        filtered = super()._filter_message(message, model=model)
        return reconcile_message(filtered, message)

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """在预算与摘要判断前过滤不支持块，并在请求副本中定稿图片身份说明文本。"""
        filtered = self._filter_request(request)
        if self.allow_images:
            finalized = await materialize_model_text(
                filtered.messages,
                resolve_attachment=self.resolve_attachment,
            )
            if finalized is not filtered.messages:
                filtered = filtered.override(messages=finalized)
        return await handler(filtered)


class ModelInputMiddleware(AgentMiddleware):
    """在重试外完成最终文本定稿、单次估值与图片编码。"""

    def __init__(
        self,
        name: str,
        backend: CompositeBackend,
        *,
        resolve_attachment: AttachmentResolver | None = None,
    ) -> None:
        """绑定当前角色可读的文件挂载与会话附件解析器。"""
        self.name_label = name
        self.backend = backend
        self.resolve_attachment = resolve_attachment

    async def awrap_model_call(
        self, request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """先定稿所有实际发送文本再估算上下文，随后仅在请求副本中编码图片。"""
        semantic = request.messages
        stored = request.state.get("messages", [])
        replacements: list[BaseMessage] = []
        # 框架通常只浅拷贝列表；元素未变时无需建立 ID 索引。
        if semantic is not stored and (len(semantic) != len(stored) or any(
            msg is not old for msg, old in zip(semantic, stored)
        )):
            originals = {message.id: message for message in stored if message.id}
            for index, message in enumerate(request.messages):
                original = originals.get(message.id)
                if original is None or message is original:
                    continue
                updated = reconcile_message(message, original)
                # 仅回写持久历史编辑（如工具清理），不将单次请求的图片身份块写回图状态。
                if not has_image_captions(updated):
                    replacements.append(updated)
                if updated is not message:
                    if semantic is request.messages:
                        semantic = list(semantic)
                    semantic[index] = updated
        # 若调用方未装配 ContextInputMiddleware，此处幂等定稿图片身份说明后再估值。
        semantic = await materialize_model_text(
            semantic,
            resolve_attachment=self.resolve_attachment,
        )
        details: dict[str, int] = {}
        breakdown = estimate_context(
            semantic, system_message=request.system_message, tools=request.tools, details=details,
        )
        messages = await encode_model_messages(
            semantic,
            self.backend,
            agent_name=self.name_label,
            resolve_attachment=self.resolve_attachment,
        )
        token = FINAL_INPUT_ESTIMATE.set((breakdown, details))
        try:
            prepared = request if messages is request.messages else request.override(messages=messages)
            response = await handler(prepared)
            if not replacements:
                return response
            return ExtendedModelResponse(model_response=response, command=Command(update={"messages": replacements}))
        finally:
            FINAL_INPUT_ESTIMATE.reset(token)


def _extract_analysis_footer(
    content: str | list[str | dict[str, Any]],
) -> tuple[str | list[str | dict[str, Any]], list[Any] | None]:
    """解析并剥离回答末尾的结构化附件分析标注，未出现标注时原样返回。"""
    if isinstance(content, str):
        match = _ANALYSIS_FOOTER_RE.search(content)
        if match is None:
            return content, None
        cleaned = content[:match.start()].rstrip()
        return cleaned, _parse_analysis_payload(match.group(1))
    if isinstance(content, list):
        for index in range(len(content) - 1, -1, -1):
            block = content[index]
            text: str | None = None
            if isinstance(block, str):
                text = block
            elif isinstance(block, dict) and block.get("type") == "text":
                text = str(block.get("text") or "")
            if text is None or not text.strip():
                continue
            match = _ANALYSIS_FOOTER_RE.search(text)
            if match is None:
                return content, None
            cleaned_text = text[:match.start()].rstrip()
            updated = list(content)
            if isinstance(block, str):
                updated[index] = cleaned_text
            else:
                updated[index] = {**block, "text": cleaned_text}
            return updated, _parse_analysis_payload(match.group(1))
    return content, None


def _parse_analysis_payload(raw_json: str) -> list[Any]:
    """解析结构化附件分析 JSON 列表，保留原始声明组数以便判断多组规则。"""
    try:
        parsed = json.loads(raw_json.strip())
    except json.JSONDecodeError:
        logger.warning("模型返回的结构化附件分析 JSON 无法解析，已忽略")
        return []
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        return parsed
    return []


def _parse_declared_attachment_ids(entry: dict[str, Any]) -> tuple[str, ...] | None:
    """严格解析单组分析声明的完整来源附件集合；任一元素非法或为空即拒绝整组。"""
    if "attachment_ids" in entry:
        raw_ids = entry.get("attachment_ids")
        if isinstance(raw_ids, str):
            raw_list: list[Any] = [raw_ids]
        elif isinstance(raw_ids, list) and raw_ids:
            raw_list = raw_ids
        else:
            return None
    elif "attachment_id" in entry:
        single_id = entry.get("attachment_id")
        if not isinstance(single_id, str):
            return None
        raw_list = [single_id]
    else:
        return None

    cleaned: list[str] = []
    for candidate in raw_list:
        if not isinstance(candidate, str):
            return None
        aid = candidate.strip()
        if not aid:
            return None
        cleaned.append(aid)
    return tuple(dict.fromkeys(cleaned))


class ModelResponseMiddleware(AgentMiddleware):
    """在重试范围内校验完整响应、提取统一的结构化附件分析，并建立可复用文本估值。"""

    def __init__(
        self,
        *,
        source_id: str,
        agent_name: str = "tutor",
        resolve_attachment: AttachmentResolver | None = None,
    ) -> None:
        """保存同轮工具思考来源、角色名及会话附件校验器。"""
        self.source_id = source_id
        self.agent_name = agent_name
        self.resolve_attachment = resolve_attachment

    async def _emit_structured_analyses(
        self,
        items: list[Any],
        clean_text: str,
    ) -> None:
        """校验每组分析的完整来源集合与独立结论规则后，通过统一流通道回传分组结论。"""
        state = TURN_ATTACHMENT_STATE.get()
        if state is None or not items:
            return
        accessed = state.accessed_for(current_agent_scope(self.agent_name))
        if not accessed:
            return
        # 按本次回答原始声明组数判定是否允许引用全文；其他组无效或被丢弃绝不把剩余组升级为全文归属。
        allow_full_reply = len(items) == 1
        call_id = CURRENT_CALL_ID.get()
        for entry in items:
            if not isinstance(entry, dict):
                continue
            declared_ids = _parse_declared_attachment_ids(entry)
            if not declared_ids:
                continue
            # 联合分析保持完整来源集合：只要任一声明附件未实读或归属无效，整组拒绝归档。
            all_verified = True
            for aid in declared_ids:
                if aid not in accessed:
                    all_verified = False
                    break
                if self.resolve_attachment is not None and await self.resolve_attachment(aid) != aid:
                    all_verified = False
                    break
            if not all_verified:
                continue

            scope = "multi" if len(declared_ids) > 1 else "single"
            focus = str(entry.get("focus") or entry.get("prompt") or "").strip()
            raw_result = entry.get("result")
            explicit_result = (
                raw_result.strip() if isinstance(raw_result, str) and raw_result.strip() else None
            )
            if explicit_result is not None:
                result_text: str | None = explicit_result
            elif allow_full_reply:
                # 仅单组分析允许省略 result：Tutor 关联整条回答（None），Worker/子代理保存自身独立回执。
                result_text = None if self.agent_name == "tutor" else clean_text
            else:
                continue
            emit_attachment_analysis(
                attachment_ids=declared_ids,
                source="model",
                agent=self.agent_name,
                scope=scope,
                prompt=focus,
                result_text=result_text,
                tool_call_id=call_id,
            )

    async def awrap_model_call(
        self, request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """只为通过协议校验的完整回复剥离内部标注、回传结构化分析并建立可复用计数。"""
        response = await handler(request)
        for index, message in enumerate(response.result):
            if isinstance(message, AIMessage):
                try:
                    validate_model_response(message)
                except Exception as exc:
                    exc.usage_metadata = message.usage_metadata
                    raise
                # 只保留同源工具续写需要的推理，随后按实际入库内容计数。
                if not message.tool_calls or message.response_metadata.get("model_source") != self.source_id:
                    message = strip_reasoning(message)
                if not message.tool_calls:
                    stripped_content, parsed_items = _extract_analysis_footer(message.content)
                    if parsed_items is not None:
                        message = replace_message(message, content=stripped_content)
                        clean_text = extract_message_text(message.content).strip()
                        if clean_text and parsed_items:
                            await self._emit_structured_analyses(parsed_items, clean_text)
                response.result[index] = message
            estimate_message_tokens(message)
        return response
