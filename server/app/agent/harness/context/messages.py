"""消息协议转换、快照规范化和思考清理；不推断摘要覆盖边界。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from deepagents.middleware.summarization import SummarizationEvent, SummarizationMiddleware
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    ToolMessage,
    convert_to_messages,
    message_to_dict,
    messages_from_dict,
)
from langgraph.types import Command

from app.agent.harness.context.images import (
    CONTENT_EXCERPT,
    CONTENT_READABLE_STATES,
    CONTENT_REFERENCE,
    attachment_reference,
    attachment_reference_block,
)
from app.agent.harness.context.tokens import estimate_context, reconcile_message, replace_message
from app.agent.runtime.contracts import ContextSnapshot
from app.core.logger import redact_log

REASONING_FIELDS = ("reasoning_content", "reasoning")
# 模型回答末尾用于声明附件分析结论的结构化标注边界。
ANALYSIS_OPEN_TAG = "<attachment_analyses>"
ANALYSIS_CLOSE_TAG = "</attachment_analyses>"
# 推理内容可能以扩展字段或内容块两种形态出现，两套集合分别用于提取与清理。
_REASONING_BLOCK_TYPES = frozenset({"thinking", "reasoning", "reasoning_content"})
_HIDDEN_BLOCK_TYPES = _REASONING_BLOCK_TYPES | {"redacted_thinking"}
_HIDDEN_FIELDS = frozenset(REASONING_FIELDS)
# 匹配内联 Base64 数据地址，仅替换数据体而保留 MIME 前缀便于排查。
_DATA_URL_RE = re.compile(r"(data:[^;,\s]+;base64,)[A-Za-z0-9+/=]{16,}")


def is_real_user_message(message: BaseMessage) -> bool:
    """判断是否为真实用户提问消息，排除摘要与框架合成的工具媒体 HumanMessage。"""
    if not isinstance(message, HumanMessage):
        return False
    kwargs = message.additional_kwargs
    if kwargs.get("lc_source") in {"summarization", "read_file_media"}:
        return False
    if kwargs.get("read_file_media_result"):
        return False
    source = kwargs.get("message_source")
    return source == "user" if source is not None else True


def _image_fold_block(block: dict[str, Any]) -> dict[str, Any]:
    """把不再保留的图片块折叠为稳定文本引用，不保留任何内联媒体正文。"""
    ref = block.get("extras")
    if isinstance(ref, dict) and ref.get("stored"):
        return attachment_reference_block(ref)
    if isinstance(ref, dict):
        return {"type": "text", "text": f"附件图片：{ref.get('filename', '未知')}", "extras": {**ref, "content_state": CONTENT_REFERENCE}}
    return {"type": "text", "text": "[历史图片已折叠为文件引用]"}


def _canonical_image_block(block: dict[str, Any]) -> dict[str, Any] | None:
    """保留图片引用块时剥离内联 Base64；无法安全保留时返回 None 由调用方折叠为引用。"""
    ref = block.get("extras")
    if block.get("deepagents_blob") is not None:
        if "base64" in block or str(block.get("url", "")).startswith("data:"):
            return {key: value for key, value in block.items() if key not in {"base64", "url"}}
        return block
    if "base64" in block or str(block.get("url", "")).startswith("data:"):
        return None
    if isinstance(ref, dict) and ref.get("stored"):
        return block
    if isinstance(block.get("url"), str) and block["url"].startswith(("http://", "https://")):
        return block
    return None


def snapshot_messages(
    messages: Sequence[BaseMessage], *, keep_images: int = 0,
) -> list[BaseMessage]:
    """生成模型无关快照：清理跨轮推理，保留当前用户图片与最近 N 张历史用户图片，其余折叠引用。"""
    last_user = max(
        (index for index, msg in enumerate(messages) if is_real_user_message(msg)),
        default=-1,
    )
    image_positions: list[tuple[int, int]] = []
    for msg_idx, message in enumerate(messages):
        if isinstance(message.content, list):
            for block_idx, block in enumerate(message.content):
                if isinstance(block, dict) and block.get("type") == "image":
                    image_positions.append((msg_idx, block_idx))
    protected = {(m, b) for m, b in image_positions if m == last_user}
    history_user_images = [
        (m, b) for m, b in image_positions
        if last_user >= 0 and m < last_user and is_real_user_message(messages[m])
    ]
    if keep_images > 0:
        protected.update(history_user_images[-keep_images:])
    snapshot: list[BaseMessage] = []
    for msg_idx, message in enumerate(messages):
        current = strip_reasoning(message) if isinstance(message, AIMessage) else message
        if isinstance(current.content, list):
            new_blocks: list[Any] | None = None
            for block_idx, block in enumerate(current.content):
                replacement = block
                if isinstance(block, dict) and block.get("type") == "image":
                    if (msg_idx, block_idx) in protected:
                        canonical = _canonical_image_block(block)
                        replacement = canonical if canonical is not None else _image_fold_block(block)
                    else:
                        replacement = _image_fold_block(block)
                elif isinstance(block, dict) and block.get("type") == "text":
                    ref = block.get("extras")
                    if (
                        isinstance(ref, dict)
                        and ref.get("stored")
                        and ref.get("kind") != "image"
                        and ref.get("content_state") == CONTENT_EXCERPT
                    ):
                        replacement = attachment_reference_block(ref)
                if replacement is not block:
                    if new_blocks is None:
                        new_blocks = list(current.content[:block_idx])
                    new_blocks.append(replacement)
                elif new_blocks is not None:
                    new_blocks.append(block)
            if new_blocks is not None:
                current = replace_message(current, content=new_blocks)
        snapshot.append(current)
    return snapshot


def build_snapshot(
    messages: Sequence[BaseMessage], *, keep_images: int = 0,
) -> ContextSnapshot:
    """唯一负责快照归一化与估值：清理推理、保留/折叠图片并生成不可变快照结果。"""
    normalized = snapshot_messages(messages, keep_images=keep_images)
    breakdown = estimate_context(normalized)
    return ContextSnapshot(
        messages=normalized,
        tokens=sum(breakdown.values()),
        breakdown=breakdown,
    )


def redact_data_url(text: str) -> str:
    """把内联 Base64 数据替换为占位符，避免日志与历史保留二进制正文。"""
    return _DATA_URL_RE.sub(r"\1[omitted]", text)


def strip_reasoning(message: AIMessage) -> AIMessage:
    """移除单条助手消息的推理字段，保留正文和工具调用。"""
    changes: dict[str, Any] = {}
    if not _HIDDEN_FIELDS.isdisjoint(message.additional_kwargs):
        # 扩展字段位于 additional_kwargs，过滤后保留其余协议字段。
        changes["additional_kwargs"] = {
            key: value for key, value in message.additional_kwargs.items() if key not in _HIDDEN_FIELDS
        }
    if isinstance(message.content, list):
        # 内容块形态（Anthropic 风格）单独剔除 thinking/reasoning 块。
        content = [block for block in message.content if not (
            isinstance(block, dict) and block.get("type") in _HIDDEN_BLOCK_TYPES
        )]
        if len(content) != len(message.content):
            changes["content"] = content
    return replace_message(message, **changes) if changes else message


def find_last_user_index(messages: Sequence[BaseMessage]) -> int:
    """定位最后一条真实用户提问消息的索引，不存在返回 -1。"""
    return max(
        (index for index, msg in enumerate(messages) if is_real_user_message(msg)),
        default=-1,
    )


def project_reasoning(
    messages: Sequence[BaseMessage], identity: str,
) -> list[BaseMessage]:
    """按最近用户消息划定轮次，仅保留当前轮同源工具续写的推理。"""
    last_user = find_last_user_index(messages)
    if last_user < 0:
        # 没有普通用户消息时退回到任意 human 消息（例如仅含摘要的退化历史）。
        last_user = max((i for i, msg in enumerate(messages) if msg.type == "human"), default=-1)
    # 仅允许“当前轮、带工具调用、且模型来源一致”的助手消息保留思考，供同一轮工具续写复用；
    # 其余历史助手消息都剥离推理字段，防止跨轮推理污染上下文。
    return [
        strip_reasoning(message)
        if isinstance(message, AIMessage) and not (
            identity and i > last_user >= 0 and message.tool_calls
            and message.response_metadata.get("model_source") == identity
        ) else message
        for i, message in enumerate(messages)
    ]


def extract_message_text(content: Any) -> str:
    """从 LangChain 消息或流式分片的 content 字段中提取纯文本（忽略思考块与非文本块）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        # 正文提取只接纳字符串和 text 块，避免图片信息或推理块混进最终回答。
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "".join(parts)
    return ""


def extract_reasoning_text(msg: BaseMessage) -> str:
    """从消息或分片的 `additional_kwargs` / 内容块中提取思考过程文本。"""
    # 扩展字段与内容块可能同时出现，优先使用扩展字段并直接返回，避免重复拼接思考。
    for key in REASONING_FIELDS:
        val = msg.additional_kwargs.get(key)
        if isinstance(val, str) and val:
            return val
    if isinstance(msg.content, list):
        parts: list[str] = []
        for block in msg.content:
            if isinstance(block, dict) and block.get("type") in _REASONING_BLOCK_TYPES:
                text = block.get("thinking") or block.get("reasoning") or block.get("text")
                if isinstance(text, str) and text:
                    parts.append(text)
        return "".join(parts)
    return ""


def dump_messages(messages: Sequence[BaseMessage]) -> list[dict[str, Any]]:
    """序列化已确认的原生上下文，保留协议字段与文本估值。"""
    return [message_to_dict(message) for message in messages]


class ContextDataError(ValueError):
    """原生上下文损坏，禁止通过空历史或纯文本继续运行。"""


def load_messages(raw: list[dict[str, Any]]) -> list[BaseMessage]:
    """严格恢复原生消息，损坏或工具关联不合法时直接报错。"""
    try:
        messages = messages_from_dict(raw)
        # 反序列化后立即做结构校验，工具调用与结果必须完整配对。
        validate_messages(messages)
    except (ValueError, TypeError, KeyError) as exc:
        # 上下文损坏时明确报错而不是静默降级为空历史，避免用户误以为历史丢失。
        raise ContextDataError("会话上下文数据损坏，请修复后继续；历史与文件仍保留") from exc
    return messages


def validate_messages(messages: Sequence[BaseMessage]) -> None:
    """检查模型输入中的工具关联；不修补或删除损坏消息。"""
    pending: set[str] = set()
    seen: set[str] = set()
    for message in messages:
        if isinstance(message, ToolMessage):
            # 工具结果必须精确对应一个尚未闭合的调用，重复返回同样视为损坏。
            if message.tool_call_id not in pending:
                raise ValueError("上下文包含无对应调用或重复返回的工具结果")
            pending.remove(message.tool_call_id)
        else:
            # 出现新消息前，上一批工具调用必须已经全部拿到结果。
            if pending:
                raise ValueError("上下文的工具调用尚未完整返回")
            if isinstance(message, AIMessage):
                # 解析失败的调用不在 tool_calls 中；只检查配对会把残缺参数当作合法普通回答。
                if message.invalid_tool_calls:
                    raise ValueError("上下文包含无法解析的工具调用")
                for call in message.tool_calls:
                    call_id = call.get("id")
                    if not call_id or not call.get("name") or call_id in seen:
                        raise ValueError("上下文包含无效或重复的工具调用 ID")
                    pending.add(call_id)
                    seen.add(call_id)
    if pending:
        raise ValueError("上下文末尾存在未完成工具调用")


def compact_tool_args(args: dict[str, Any], *, text_limit: int | None) -> dict[str, Any]:
    """脱敏结构化参数，调用方决定日志、摘要或历史保留的单字段长度。"""
    def clean(value: Any) -> Any:
        """保留参数结构，仅截短长文本值。"""
        if isinstance(value, str):
            # 所有字符串先过日志脱敏规则，命中密钥模式的内容替换为占位符。
            value = redact_log(value)
            return value if text_limit is None or len(value) <= text_limit else value[:text_limit] + "…"
        if isinstance(value, dict):
            # 敏感键整值替换为 [redacted]，不做部分保留；键名忽略大小写与连字符差异。
            return {
                key: "[redacted]" if str(key).lower().replace("-", "_") in {
                    "api_key", "apikey", "password", "passwd", "authorization", "access_token", "refresh_token", "secret", "token",
                } else clean(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            # 列表逐项递归清洗，保持原有顺序与嵌套结构。
            return [clean(item) for item in value]
        return value

    return clean(args)


def extract_command_messages(result: ToolMessage | Command) -> list[BaseMessage]:
    """统一从普通工具回执或 LangGraph Command.update（支持 dict 与键值对序列）中提取消息列表。"""
    if isinstance(result, ToolMessage):
        return [result]
    updates = dict(result.update or ())
    if "messages" not in updates:
        return []
    value = updates["messages"]
    return convert_to_messages([value] if isinstance(value, (BaseMessage, dict)) else value)


def shrink_document_excerpts(
    messages: list[BaseMessage],
) -> tuple[list[BaseMessage], list[BaseMessage]]:
    """本轮输入超预算时先将可缩减的文档正文块收敛为全文引用，保留用户文字与全部图片顺序。"""
    updated = messages
    replacements: list[BaseMessage] = []
    for index, msg in enumerate(messages):
        # 只处理多块用户消息；字符串内容、工具与助手消息保持不变。
        if not isinstance(msg, HumanMessage) or isinstance(msg.content, str):
            continue
        new_content = msg.content
        for pos, block in enumerate(msg.content):
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            ref = block.get("extras")
            # 仅收敛仍为可读正文状态、且带原件路径的文档块；图片引用等无需重复处理。
            if (
                not isinstance(ref, dict)
                or not ref.get("stored")
                or ref.get("kind") == "image"
                or ref.get("content_state") not in CONTENT_READABLE_STATES
            ):
                continue
            compact_text = attachment_reference({**ref, "content_state": CONTENT_EXCERPT})
            # 引用文案本身比原文还长时不值得替换，避免反而增大上下文。
            if len(str(block.get("text") or "")) <= len(compact_text):
                continue
            # 首次命中时才复制块列表，未修改的消息保持原引用。
            if new_content is msg.content:
                new_content = list(msg.content)
            new_content[pos] = attachment_reference_block(ref, text=compact_text)
        if new_content is not msg.content:
            replaced = replace_message(msg, content=new_content)
            if updated is messages:
                updated = list(messages)
            updated[index] = replaced
            replacements.append(replaced)
    return updated, replacements


def effective_messages(original: list[BaseMessage], event: SummarizationEvent | None) -> list[BaseMessage]:
    """将图状态中的摘要事件应用于当前消息序列，并还原跨工具链摘要时受保护的本轮提问。"""
    if event is None:
        return original
    # 官方投影把被摘要覆盖的旧消息替换为单条摘要事件，但可能丢失当前轮受保护的用户消息。
    projected = SummarizationMiddleware._apply_event_to_messages(original, event)
    preserved_id = event.get("preserved_user_id")
    preserved_msg = event.get("preserved_user_message")
    if (preserved_id or preserved_msg is not None) and projected:
        # 优先按消息 ID 回原序列查找受保护提问，缺失 ID 时退回事件携带的快照。
        latest_user = next(
            (msg for msg in original if preserved_id and msg.id == preserved_id),
            preserved_msg,
        )
        # 若投影结果已包含该提问则不重复插入；否则紧跟在摘要消息之后还原。
        if latest_user is not None and not any(
            (preserved_id and msg.id == preserved_id) or msg is latest_user
            for msg in projected[1:]
        ):
            projected = [projected[0], latest_user, *projected[1:]]
    by_id = {message.id: message for message in original if message.id}
    # 投影出的消息对象可能来自旧状态快照，按 ID 回查原始状态并校正继承的 token 缓存。
    return [reconcile_message(message, by_id.get(message.id)) for message in projected]
