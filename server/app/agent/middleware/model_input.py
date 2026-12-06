"""准备模型输入及校验模型响应，观测中间件只读取最终请求。"""

from collections.abc import Awaitable, Callable
from typing import Any
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.language_models import BaseChatModel

from langchain.agents.middleware.types import (
    AgentMiddleware, AgentState, ExtendedModelResponse, ModelRequest, ModelResponse,
)
from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware
from langgraph.types import Command
from langgraph.runtime import Runtime

from app.agent.contracts import ChatPrincipal
from app.agent.messages import (
    TURN_IMAGE_STATE, attachment_reference, encode_model_messages, project_reasoning, restore_turn_images, strip_reasoning,
)
from app.agent.metrics import FINAL_INPUT_ESTIMATE
from app.agent.tokens import estimate_context, estimate_message_tokens, reconcile_message
from app.agent.model import validate_model_response
from app.config import AppSettings


class ContextInputMiddleware(UnsupportedContentMiddleware):
    """进入图时确定推理范围，每次预算判断前过滤不支持的内容。"""

    def __init__(self, *, allow_images: bool, source_id: str) -> None:
        """保存当前模型配置的图片输入能力。"""
        self.allow_images = allow_images
        self.source_id = source_id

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
        """不支持的附件保留可供工具读取的原件引用。"""
        if block.get("extras", {}).get("stored"):
            return {"type": "text", "text": attachment_reference(block["extras"]), "extras": block["extras"]}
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


class ModelInputMiddleware(AgentMiddleware):
    """在重试外准备一次本轮图片与文本输入。"""

    def __init__(self, name: str, *, principal: ChatPrincipal, cfg: AppSettings) -> None:
        """保存模型输入所需的会话身份与配置。"""
        self.name_label = name
        self.principal = principal
        self.cfg = cfg

    async def awrap_model_call(
        self, request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """准备最终消息，后续相同请求的重试复用编码与文本估值。"""
        semantic = request.messages
        stored = request.state.get("messages", [])
        replacements: list[BaseMessage] = []
        if semantic is not stored:
            originals = {message.id: message for message in stored if message.id}
            for index, message in enumerate(request.messages):
                original = originals.get(message.id)
                if original is None or message is original:
                    continue
                updated = reconcile_message(message, original)
                replacements.append(updated)
                if updated is not message:
                    if semantic is request.messages:
                        semantic = list(semantic)
                    semantic[index] = updated
        # 摘要覆盖的本轮原图只补入本次请求，不能作为图状态更新。
        image_state = TURN_IMAGE_STATE.get()
        if self.name_label == "tutor" and image_state and image_state.input_images:
            semantic = restore_turn_images(semantic, image_state.input_images)
        details: dict[str, int] = {}
        breakdown = estimate_context(
            semantic, system_message=request.system_message, tools=request.tools, details=details,
        )
        messages = await encode_model_messages(
            semantic, workspace_root=self.principal.workspace_dir, cfg=self.cfg,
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


class ModelResponseMiddleware(AgentMiddleware):
    """在重试范围内校验完整响应，并给入历史的回复建立文本估值。"""

    def __init__(self, *, source_id: str) -> None:
        """保存同轮工具思考允许回传的模型来源。"""
        self.source_id = source_id

    async def awrap_model_call(
        self, request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """只为通过协议校验的完整回复建立可复用计数。"""
        response = await handler(request)
        for message in response.result:
            if isinstance(message, AIMessage):
                try:
                    validate_model_response(message)
                except Exception as exc:
                    exc.usage_metadata = message.usage_metadata
                    raise
        # 回复属于当前轮，只需处理新增消息，无需重新遍历请求历史。
        response.result = [
            strip_reasoning(message)
            if isinstance(message, AIMessage) and not (
                message.tool_calls and message.response_metadata.get("model_source") == self.source_id
            ) else message
            for message in response.result
        ]
        for message in response.result:
            estimate_message_tokens(message)
        return response
