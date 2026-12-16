"""模型响应校验、结构化附件分析尾注提取与最终流式对账中间件。"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware.types import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage
from loguru import logger

from app.agent.harness.context.images import (
    TURN_ATTACHMENT_STATE,
    current_agent_scope,
    resolve_attachment_cached,
)
from app.agent.harness.context.messages import (
    ANALYSIS_CLOSE_TAG,
    ANALYSIS_OPEN_TAG,
    extract_message_text,
    extract_reasoning_text,
    strip_reasoning,
)
from app.agent.harness.context.tokens import estimate_message_tokens, replace_message
from app.agent.harness.metrics import emit_attachment_analysis, emit_model_response
from app.agent.runtime.contracts import AttachmentResolver
from app.agent.runtime.model import attach_usage, validate_model_response
from app.core.logger import CURRENT_CALL_ID

# 匹配回答末尾的结构化附件分析标注块（含前置换行），仅从末尾锚定避免误删正文中的同名文本。
_ANALYSIS_FOOTER_RE = re.compile(
    rf"\n?{re.escape(ANALYSIS_OPEN_TAG)}([\s\S]*?){re.escape(ANALYSIS_CLOSE_TAG)}\s*$"
)


def _parse_analysis_payload(raw_json: str) -> list[Any]:
    """解析结构化附件分析 JSON 列表，保留原始声明组数以便判断多组规则。"""
    try:
        parsed = json.loads(raw_json.strip())
    except json.JSONDecodeError:
        # 标注无法解析时只忽略分析结论，不中断本轮回答提交。
        logger.warning("模型返回的结构化附件分析 JSON 无法解析，已忽略")
        return []
    # 单组允许对象简写，多组必须显式数组；原始组数保留给后续“是否允许全文归属”判断。
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        return parsed
    return []


def _extract_analysis_footer(
    content: str | list[str | dict[str, Any]],
) -> tuple[str | list[str | dict[str, Any]], list[Any] | None]:
    """解析并剥离回答末尾的结构化附件分析标注，未出现标注时原样返回。"""
    if isinstance(content, str):
        match = _ANALYSIS_FOOTER_RE.search(content)
        if match is None:
            return content, None
        # 去掉标注块及其前置空白，剩余正文才是展示给用户的最终回答。
        cleaned = content[:match.start()].rstrip()
        return cleaned, _parse_analysis_payload(match.group(1))
    if isinstance(content, list):
        # 多块内容只检查最后一个非空文本块，标注必须位于回答末尾。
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
            # 仅复制命中的文本块，其余内容块保持原引用。
            updated = list(content)
            if isinstance(block, str):
                updated[index] = cleaned_text
            else:
                updated[index] = {**block, "text": cleaned_text}
            return updated, _parse_analysis_payload(match.group(1))
    return content, None


def _parse_declared_attachment_ids(entry: dict[str, Any]) -> tuple[str, ...] | None:
    """严格解析单组分析声明的完整来源附件集合；任一元素非法或为空即拒绝整组。"""
    if "attachment_ids" in entry:
        # 优先按复数字段解析：兼容单字符串简写与非空列表两种输入。
        raw_ids = entry.get("attachment_ids")
        if isinstance(raw_ids, str):
            raw_list: list[Any] = [raw_ids]
        elif isinstance(raw_ids, list) and raw_ids:
            raw_list = raw_ids
        else:
            return None
    elif "attachment_id" in entry:
        # 兼容旧式单数字段 attachment_id。
        single_id = entry.get("attachment_id")
        if not isinstance(single_id, str):
            return None
        raw_list = [single_id]
    else:
        return None

    cleaned: list[str] = []
    for candidate in raw_list:
        # 任一声明元素非法或为空白都会拒绝整组，防止部分归属造成误归档。
        if not isinstance(candidate, str):
            return None
        aid = candidate.strip()
        if not aid:
            return None
        cleaned.append(aid)
    # 去重但保留声明顺序。
    return tuple(dict.fromkeys(cleaned))


class ModelResponseMiddleware(AgentMiddleware):
    """在重试范围内校验完整响应、提取统一的结构化附件分析，并建立可复用文本估值。"""

    def __init__(
        self,
        *,
        source_id: str,
        agent_name: str = "tutor",
        resolve_attachment: AttachmentResolver | None = None,
        emit_response: bool = False,
    ) -> None:
        """保存同轮工具思考来源、角色名、附件校验器及是否上报最终对账事件。"""
        self.source_id = source_id
        self.agent_name = agent_name
        self.resolve_attachment = resolve_attachment
        self.emit_response = emit_response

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
            # 本轮该作用域没有实际读取过任何附件，模型不能凭空声明分析结论。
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
                # 有解析器时再验证 ID 确实属于当前会话，防止模型伪造或跨会话引用。
                if (
                    self.resolve_attachment is not None
                    and await resolve_attachment_cached(aid, self.resolve_attachment, state) != aid
                ):
                    all_verified = False
                    break
            if not all_verified:
                continue

            focus = str(entry.get("focus") or entry.get("prompt") or "").strip()
            raw_result = entry.get("result")
            explicit_result = (
                raw_result.strip() if isinstance(raw_result, str) and raw_result.strip() else None
            )
            if explicit_result is not None:
                # 模型给出了独立结论文本，直接作为该组分析结果。
                result_text: str | None = explicit_result
            elif allow_full_reply:
                # 仅单组分析允许省略 result：Tutor 关联整条回答（None），Worker/子代理保存自身独立回执。
                result_text = None if self.agent_name == "tutor" else clean_text
            else:
                # 多组分析中某组未给 result，无法判定结论归属，跳过该组。
                continue
            emit_attachment_analysis(
                attachment_ids=declared_ids,
                source="model",
                agent=self.agent_name,
                prompt=focus,
                result_text=result_text,
                tool_call_id=call_id,
            )

    async def awrap_model_call(
        self, request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """校验响应、在剥离思考前提取对账文本、回传结构化分析并建立可复用计数。"""
        response = await handler(request)
        last_ai: AIMessage | None = None
        last_reasoning = ""
        for index, message in enumerate(response.result):
            if isinstance(message, AIMessage):
                try:
                    validate_model_response(message)
                except Exception as exc:
                    # 校验失败时附带已收到的 usage 再上抛，计费统计不因响应协议错误而丢失。
                    attach_usage(exc, message.usage_metadata)
                    raise
                # 在清理最终回复的思考字段前提取文本，保证非流式对账事件能拿到完整思考内容。
                reasoning_text = extract_reasoning_text(message)
                # 只有当前轮同源工具续写消息保留思考；最终回答与其他历史消息直接剥离。
                if not message.tool_calls or message.response_metadata.get("model_source") != self.source_id:
                    message = strip_reasoning(message)
                if not message.tool_calls:
                    # 最终回答可能带结构化附件分析标注：剥离后作为普通正文提交，同时回传分析分组。
                    stripped_content, parsed_items = _extract_analysis_footer(message.content)
                    if parsed_items is not None:
                        message = replace_message(message, content=stripped_content)
                        clean_text = extract_message_text(message.content).strip()
                        if clean_text and parsed_items:
                            await self._emit_structured_analyses(parsed_items, clean_text)
                response.result[index] = message
                last_ai = message
                last_reasoning = reasoning_text
            # 主动为响应消息建立文本估值缓存，后续预算统计与落库快照可直接复用。
            estimate_message_tokens(message)
        if self.emit_response and last_ai is not None and (call_id := CURRENT_CALL_ID.get()):
            # 仅根智能体开启对账事件，非流式调用可据此校正前端已展示的流式文本。
            emit_model_response(
                call_id=call_id,
                text=extract_message_text(last_ai.content),
                reasoning=last_reasoning,
            )
        return response
