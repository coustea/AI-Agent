"""ModelGate 模型能力快照、目标模型标识与工具内模型调用的 Usage 开关。

Token 估算、上下文预算与 Usage 记账全部由 ModelGate 持有；本模块保存服务层从
`GET /v1/models` 取得的目录能力快照，供模型客户端 profile 和视觉覆盖模型查询，
不再维护本地模型能力配置或重复计算预算。
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from app.core.config import settings


class ModelGateError(RuntimeError):
    """ModelGate 不可用、拒绝请求或模型运行时配置不合法。"""


@dataclass(frozen=True)
class ModelCapabilities:
    """网关模型目录声明的单个模型能力，是模型 profile 与工具能力的唯一来源。"""

    inputs: frozenset[str]
    supports_tools: bool
    context_window: int
    max_output_tokens: int

    @property
    def supports_images(self) -> bool:
        """判断模型是否接受内联图片输入。"""
        return "image" in self.inputs


# 当前 Chat Run 的稳定标识，透传到每个物理模型请求的 X-Run-ID 请求头。
ACTIVE_RUN_ID: ContextVar[str | None] = ContextVar("modelgate_run_id", default=None)
# 当前物理模型请求的唯一标识，透传到 X-Call-ID 并随响应元数据关联 Usage 事件。
ACTIVE_MODEL_CALL_ID: ContextVar[str | None] = ContextVar("modelgate_call_id", default=None)
# 仅工具自身直接发起的模型调用显式关闭 Usage，例如视觉工具的子模型调用。
_SUPPRESS_MODEL_USAGE: ContextVar[bool] = ContextVar("suppress_model_usage", default=False)


def model_usage_suppressed() -> bool:
    """判断当前模型调用是否被显式标记为不记入 Run Usage。"""
    return _SUPPRESS_MODEL_USAGE.get()


@contextmanager
def suppress_model_usage() -> Iterator[None]:
    """在单个工具内部模型调用的作用域内要求网关关闭 Usage 记录。"""
    token = _SUPPRESS_MODEL_USAGE.set(True)
    try:
        yield
    finally:
        _SUPPRESS_MODEL_USAGE.reset(token)


def _source_id(base_url: str, model: str) -> str:
    """按网关根地址与模型计算推理历史归属标识，避免地址表示变化改变历史来源语义。"""
    root = base_url.rstrip("/")
    if urlsplit(root).path.rstrip("/").endswith("/v1"):
        root = root.removesuffix("/v1").rstrip("/")
    return hashlib.sha256(f"{root}:{model}".encode()).hexdigest()


@dataclass(frozen=True)
class ModelRuntime:
    """单次运行的目标模型、用户 API Key 与网关目录能力快照；会话由网关内部处理。"""

    model: str
    api_key: str
    catalog: Mapping[str, ModelCapabilities] = field(repr=False)

    def __post_init__(self) -> None:
        """规范化目标模型名称，保证快照键和请求模型名一致。"""
        object.__setattr__(self, "model", self.model.strip())

    @property
    def source_id(self) -> str:
        """当前模型与网关地址派生的历史推理归属标识，不包含用户密钥。"""
        return _source_id(settings.model_gate.base_url, self.model)

    def capabilities_for(self, model: str | None = None) -> ModelCapabilities:
        """按目标模型查询本轮目录快照；未知模型视为外部协议不一致。"""
        target = (model or self.model).strip()
        try:
            return self.catalog[target]
        except KeyError:
            raise ModelGateError(f"ModelGate 模型目录中不存在模型：{target}") from None

    @property
    def capabilities(self) -> ModelCapabilities:
        """返回本轮当前模型的能力。"""
        return self.capabilities_for(self.model)


def require_runtime(runtime: ModelRuntime | None) -> ModelRuntime:
    """取显式传入的用户模型运行时；缺失时失败，不提供生产默认回退。"""
    if runtime is None:
        raise ModelGateError("模型运行时必须由服务层显式解析")
    return runtime
