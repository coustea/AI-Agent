"""模型注册配置：仅从 server/models.json 读取厂商连接、模型能力与思考参数映射。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.config.config import SERVER_DIR

MODELS_FILE = SERVER_DIR / "models.json"
REASONING_LEVELS = ("off", "low", "high", "max")
ENABLED_EFFORTS = ("low", "high", "max")
_OUTPUT_LIMIT_FIELDS = frozenset({"", "max_tokens", "max_completion_tokens"})


@dataclass(frozen=True)
class ModelSpec:
    """单个模型的静态能力、请求参数映射与所属厂商连接信息。"""

    id: str
    provider: str
    upstream_model: str
    base_url: str
    api_key: str = field(repr=False)
    vision: bool
    context_window: int
    max_output_tokens: int
    output_limit_field: str
    stream_usage: bool
    reasoning: Mapping[str, dict[str, Any]]
    timeout_seconds: float
    max_retries: int

    @property
    def owned_by(self) -> str:
        """模型目录展示与分组使用的厂商名。"""
        return self.provider

    @property
    def input_budget(self) -> int:
        """输入预算 = 上下文窗口减去输出预留 Token。"""
        return max(0, self.context_window - self.max_output_tokens)

    @property
    def reasoning_modes(self) -> tuple[str, ...]:
        """模型支持的规范思考档位（不含关闭档）。"""
        return tuple(level for level in ENABLED_EFFORTS if level in self.reasoning)

    def to_dict(self) -> dict[str, Any]:
        """转换为 GET /api/v1/models 的模型目录项。"""
        return {
            "id": self.id,
            "object": "model",
            "provider": self.provider,
            "owned_by": self.owned_by,
            "vision": self.vision,
            "context_window": self.context_window,
            "max_output_tokens": self.max_output_tokens,
            "input_budget": self.input_budget,
            "reasoning_modes": list(self.reasoning_modes),
        }


@dataclass(frozen=True)
class ModelRegistry:
    """启动时加载的模型注册表：有序模型列表。"""

    models: tuple[ModelSpec, ...]

    def get(self, model_id: str) -> ModelSpec | None:
        """按模型 ID 查找模型规格。"""
        target = model_id.strip()
        return next((spec for spec in self.models if spec.id == target), None)


def _field(raw: dict[str, Any], key: str, *, context: str = "") -> Any:
    """读取配置对象中的必填字段，缺失时抛出配置错误。"""
    if key not in raw:
        location = f"{context}.{key}" if context else key
        raise ValueError(f"models.json {location} 为必填字段")
    return raw[key]


def _require_int(value: Any, *, context: str, minimum: int) -> int:
    """校验整数字段类型与下界。"""
    if type(value) is not int or value < minimum:
        raise ValueError(f"models.json {context} 必须是不小于 {minimum} 的整数")
    return value


def _parse_reasoning(raw: Any, *, context: str) -> dict[str, dict[str, Any]]:
    """校验按规范思考档位配置的请求参数映射。"""
    if not isinstance(raw, dict):
        raise ValueError(f"models.json {context}.reasoning 必须是对象")
    parsed: dict[str, dict[str, Any]] = {}
    for level, params in raw.items():
        if level not in REASONING_LEVELS:
            raise ValueError(f"models.json {context}.reasoning 包含不支持的档位：{level}")
        if not isinstance(params, dict):
            raise ValueError(f"models.json {context}.reasoning.{level} 必须是对象")
        parsed[level] = dict(params)
    if parsed and "off" not in parsed:
        raise ValueError(f"models.json {context}.reasoning 必须包含 off 档位")
    return parsed


def _parse_model(
    raw: Any,
    *,
    context: str,
    provider: str,
    base_url: str,
    api_key: str,
    timeout_seconds: float,
    max_retries: int,
) -> ModelSpec:
    """校验单个模型条目并构造 ModelSpec。"""
    if not isinstance(raw, dict):
        raise ValueError(f"models.json {context} 必须是对象")
    model_id = _field(raw, "id", context=context)
    if not isinstance(model_id, str) or not model_id.strip():
        raise ValueError(f"models.json {context}.id 必须是非空字符串")
    model_id = model_id.strip()
    upstream = _field(raw, "upstream_model", context=context)
    if not isinstance(upstream, str) or not upstream.strip():
        raise ValueError(f"models.json {context}.upstream_model 必须是非空字符串")

    raw_inputs = _field(raw, "inputs", context=context)
    if (
        not isinstance(raw_inputs, list)
        or not raw_inputs
        or any(item not in {"text", "image"} for item in raw_inputs)
    ):
        raise ValueError(f"models.json {context}.inputs 必须是由 text / image 组成的非空数组")

    context_window = _require_int(
        _field(raw, "context_window", context=context),
        context=f"{context}.context_window",
        minimum=1,
    )
    max_output_tokens = _require_int(
        _field(raw, "max_output_tokens", context=context),
        context=f"{context}.max_output_tokens",
        minimum=0,
    )
    if max_output_tokens >= context_window:
        raise ValueError(f"models.json {context}.max_output_tokens 必须小于 context_window")

    output_limit_field = _field(raw, "output_limit_field", context=context)
    if output_limit_field not in _OUTPUT_LIMIT_FIELDS:
        raise ValueError(
            f"models.json {context}.output_limit_field 只允许 max_tokens / max_completion_tokens / 空字符串"
        )
    stream_usage = _field(raw, "stream_usage", context=context)
    if not isinstance(stream_usage, bool):
        raise ValueError(f"models.json {context}.stream_usage 必须是布尔值")

    return ModelSpec(
        id=model_id,
        provider=provider,
        upstream_model=upstream.strip(),
        base_url=base_url,
        api_key=api_key,
        vision="image" in raw_inputs,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        output_limit_field=output_limit_field,
        stream_usage=stream_usage,
        reasoning=_parse_reasoning(_field(raw, "reasoning", context=context), context=context),
        timeout_seconds=timeout_seconds,
        max_retries=max_retries,
    )


def parse_registry(raw: Any) -> ModelRegistry:
    """解析并校验 models.json 数据对象，所有字段必须显式提供。"""
    if not isinstance(raw, dict):
        raise ValueError("models.json 顶层必须是对象")
    timeout_raw = _field(raw, "timeout_seconds")
    if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, (int, float)) or timeout_raw <= 0:
        raise ValueError("models.json timeout_seconds 必须是正数")
    max_retries = _require_int(
        _field(raw, "max_retries"), context="max_retries", minimum=0,
    )
    providers_raw = _field(raw, "providers")
    if not isinstance(providers_raw, dict) or not providers_raw:
        raise ValueError("models.json providers 必须是非空对象")

    specs: list[ModelSpec] = []
    seen: set[str] = set()
    for provider_id, provider_raw in providers_raw.items():
        context = f"providers.{provider_id}"
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise ValueError("models.json provider id 必须是非空字符串")
        if not isinstance(provider_raw, dict):
            raise ValueError(f"models.json {context} 必须是对象")
        base_url = _field(provider_raw, "base_url", context=context)
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError(f"models.json {context}.base_url 必须是非空字符串")
        api_key = _field(provider_raw, "api_key", context=context)
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError(f"models.json {context}.api_key 必须是非空字符串")
        models_raw = _field(provider_raw, "models", context=context)
        if not isinstance(models_raw, list) or not models_raw:
            raise ValueError(f"models.json {context}.models 必须是非空数组")
        for index, item in enumerate(models_raw):
            spec = _parse_model(
                item,
                context=f"{context}.models[{index}]",
                provider=provider_id.strip(),
                base_url=base_url.strip(),
                api_key=api_key.strip(),
                timeout_seconds=float(timeout_raw),
                max_retries=max_retries,
            )
            if spec.id in seen:
                raise ValueError(f"models.json 模型 id 重复：{spec.id}")
            seen.add(spec.id)
            specs.append(spec)

    return ModelRegistry(models=tuple(specs))


def load_registry(path: Path = MODELS_FILE) -> ModelRegistry:
    """读取模型配置文件并构建注册表；文件缺失或格式错误直接阻止启动。"""
    if not path.is_file():
        raise ValueError(f"缺少模型配置文件：{path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"模型配置文件 JSON 解析失败：{exc}") from exc
    return parse_registry(data)


REGISTRY = load_registry()
