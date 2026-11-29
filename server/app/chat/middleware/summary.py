"""滚动摘要的中间件装配：复用官方 SummarizationMiddleware，只接管摘要调用本身。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from uuid import uuid4

from deepagents.middleware.summarization import SummarizationMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage, message_to_dict

from app.chat.messages import extract_message_text
from app.chat.middleware.tokens import count_context_tokens
from app.chat.middleware.trace import TraceMiddleware, model_details, model_result
from app.chat.model import RETRY_ERRORS
from app.chat.prompt import load_prompt
from app.chat.schemas import RunResult
from app.chat.workspace import ChatPrincipal, WorkspaceBackend
from app.config import AppSettings


def build_summary_middleware(
    model: BaseChatModel,
    *,
    name: str,
    backend: WorkspaceBackend,
    principal: ChatPrincipal,
    result: RunResult,
    cfg: AppSettings,
    budget: int,
) -> SummarizationMiddleware:
    """装配官方摘要中间件，只通过公开 summarizer 入口补充重试与观测。

    Args:
        model: 用于滚动摘要的共享模型。
        name: 当前代理名称，用于区分并行执行的摘要日志。
        backend: 本轮会话的组合后端。
        principal: 已认证身份和目录。
        result: 本轮观测容器。
        cfg: 运行配置。
        budget: 模型输入 Token 预算。

    Returns:
        触发阈值与保留比例已按预算配置的官方摘要中间件。
    """
    summary_prompt = load_prompt("summary")
    retrying_model = model.with_retry(
        retry_if_exception_type=RETRY_ERRORS,
        stop_after_attempt=cfg.text_model.max_retries + 1,
    )
    trace = TraceMiddleware(name + "_summary", result=result, principal=principal)

    async def summarize(messages: Sequence[BaseMessage]) -> str:
        """以单层重试调用摘要模型，并记录本次摘要的完整观测。"""
        prompt = summary_prompt.format(
            messages=json.dumps([message_to_dict(m) for m in messages], ensure_ascii=False)
        )
        async with trace.observe(
            phase="model",
            name="summary",
            call_id=uuid4().hex,
            detail=model_details(model),
        ) as outcome:
            response = await retrying_model.ainvoke(prompt)
            text = extract_message_text(response.content).strip()
            if not text:
                raise ValueError("摘要模型未返回有效摘要")
            outcome["detail"] = model_details(model) + "\n" + model_result(response)
        return text

    return SummarizationMiddleware(
        model=model,
        backend=backend,
        trigger=("tokens", int(budget * 0.8)),
        keep=("tokens", int(budget * 0.2)),
        token_counter=count_context_tokens,
        trim_tokens_to_summarize=None,
        summarizer=summarize,
    )
