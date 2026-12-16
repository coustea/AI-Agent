"""跨厂商大模型协议适配层：以声明式 WireProtocol 统一驱动载荷编译、摘要与启动自检。"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from app.core.config import (
    BaseModelEndpointSettings,
    ModelProvider,
    ReasoningEffort,
    is_openai_gpt5,
    is_openai_o_series,
)

MaxTokensField = Literal["max_tokens", "max_completion_tokens"]
SamplingInThinking = Literal["send", "omit"]
ThinkingMode = Literal["toggleable", "always_on", "unsupported"]
EffortLocation = Literal["top_level", "chat_template_kwargs", "thinking_budget"]

# 各厂商 reasoning_effort 归一化映射表：确保跨厂商传参合法，不触发上游枚举 400。
_NEMOTRON_ULTRA_EFFORT: dict[ReasoningEffort, str] = {
    "minimal": "medium",
    "low": "medium",
    "medium": "medium",
    "high": "high",
    "xhigh": "high",
    "max": "high",
}
_NEMOTRON_SUPER_EFFORT: dict[ReasoningEffort, str] = {
    "minimal": "low",
    "low": "low",
    "medium": "low",
    "high": "high",
    "xhigh": "high",
    "max": "high",
}
_DEEPSEEK_EFFORT: dict[ReasoningEffort, str] = {
    "minimal": "low",
    "low": "low",
    "medium": "high",
    "high": "high",
    "xhigh": "max",
    "max": "max",
}
_MINIMAX_EFFORT: dict[ReasoningEffort, str] = {
    "minimal": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
}
_OPENAI_GPT5_EFFORT: dict[ReasoningEffort, str] = {
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "high",
}
_OPENAI_O_SERIES_EFFORT: dict[ReasoningEffort, str] = {
    "minimal": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "high",
    "max": "high",
}
# DashScope 通义千问思考预算比例：按 max_output_tokens 换算，使 reasoning_effort 真实生效。
_DASHSCOPE_BUDGET_RATIO: dict[ReasoningEffort, float] = {
    "minimal": 0.15,
    "low": 0.25,
    "medium": 0.50,
    "high": 0.75,
    "xhigh": 0.90,
    "max": 1.00,
}


@dataclass(frozen=True)
class WireProtocol:
    """不可变的声明式跨厂商 Wire 协议描述，由 provider 与模型族共同决定。"""

    provider: ModelProvider
    thinking_style: str
    max_tokens_field: MaxTokensField = "max_tokens"
    thinking_mode: ThinkingMode = "toggleable"
    sampling_in_thinking: SamplingInThinking = "send"
    allow_developer_role: bool = False
    # 思考开/关时协议层自动注入的静态 extra_body 模板（由编译层深拷贝并深度合并）。
    extra_on: Mapping[str, Any] = field(default_factory=dict)
    extra_off: Mapping[str, Any] = field(default_factory=dict)
    # reasoning_effort 的载荷位置、上游枚举映射与关闭思考时的降级值。
    effort_location: EffortLocation = "top_level"
    effort_map: Mapping[ReasoningEffort, str] | None = None
    effort_off: str | None = None
    # True 表示仅在用户显式配置了 reasoning_effort 时，关闭思考才发送 effort_off。
    effort_off_requires_config: bool = False
    # 无法完全关闭思考时的启动告警说明（例如 MiniMax 官方降级为 low）。
    off_downgrade_warning: str | None = None

    def normalize_effort(self, effort: ReasoningEffort) -> str:
        """按协议声明的枚举映射表归一化 reasoning_effort，无映射表时原样返回。"""
        return self.effort_map[effort] if self.effort_map is not None else effort

    def is_thinking_active(self, enable_thinking: bool) -> bool:
        """判断本次调用在上游实际是否处于推理激活期。"""
        if self.thinking_mode == "always_on":
            return True
        if self.thinking_mode == "unsupported":
            return False
        return enable_thinking


def _deep_merge_dicts(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """递归深度合并嵌套字典：同名子字典按层合并，标量与列表以 override 优先。"""
    merged = copy.deepcopy(dict(base))
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge_dicts(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def resolve_protocol(config: BaseModelEndpointSettings) -> WireProtocol:
    """根据供应商与模型族解析唯一的声明式 Wire 协议。"""
    provider = config.provider
    lower = config.model.strip().lower()

    if provider == "nvidia":
        if "minimax" in lower:
            return WireProtocol(
                provider=provider,
                thinking_style="nim_minimax",
                extra_on={"chat_template_kwargs": {"thinking_mode": "enabled"}},
                extra_off={"chat_template_kwargs": {"thinking_mode": "disabled"}},
                effort_location="chat_template_kwargs",
            )
        if "nemotron" in lower:
            effort_map = (
                _NEMOTRON_ULTRA_EFFORT
                if "ultra" in lower
                else _NEMOTRON_SUPER_EFFORT
                if "super" in lower
                else None
            )
            return WireProtocol(
                provider=provider,
                thinking_style="nim_nemotron",
                extra_on={"chat_template_kwargs": {"enable_thinking": True}},
                extra_off={"chat_template_kwargs": {"enable_thinking": False}},
                effort_map=effort_map,
                effort_off="none",
            )
        if "deepseek" in lower:
            return WireProtocol(
                provider=provider,
                thinking_style="nim_deepseek",
                extra_on={"chat_template_kwargs": {"thinking": True}},
                extra_off={"chat_template_kwargs": {"thinking": False}},
                effort_map=_DEEPSEEK_EFFORT,
            )
        return WireProtocol(
            provider=provider,
            thinking_style="nim_enable",
            extra_on={"chat_template_kwargs": {"enable_thinking": True}},
            extra_off={"chat_template_kwargs": {"enable_thinking": False}},
        )

    if provider == "deepseek":
        return WireProtocol(
            provider=provider,
            thinking_style="deepseek",
            sampling_in_thinking="omit",
            extra_on={"thinking": {"type": "enabled"}},
            extra_off={"thinking": {"type": "disabled"}},
            effort_map=_DEEPSEEK_EFFORT,
        )

    if provider == "minimax":
        return WireProtocol(
            provider=provider,
            thinking_style="minimax_official",
            max_tokens_field="max_completion_tokens",
            extra_on={"reasoning_split": True},
            extra_off={"reasoning_split": True},
            effort_map=_MINIMAX_EFFORT,
            effort_off="low",
            effort_off_requires_config=True,
            off_downgrade_warning=(
                "MiniMax 官方协议不支持完全关闭思考，非思考/摘要请求将自动降级为 reasoning_effort='low'"
            ),
        )

    if provider == "openai":
        if is_openai_o_series(lower):
            return WireProtocol(
                provider=provider,
                thinking_style="openai_o_series",
                max_tokens_field="max_completion_tokens",
                thinking_mode="always_on",
                sampling_in_thinking="omit",
                allow_developer_role=True,
                effort_map=_OPENAI_O_SERIES_EFFORT,
                effort_off="low",
            )
        if is_openai_gpt5(lower):
            return WireProtocol(
                provider=provider,
                thinking_style="openai_gpt5",
                max_tokens_field="max_completion_tokens",
                sampling_in_thinking="omit",
                allow_developer_role=True,
                effort_map=_OPENAI_GPT5_EFFORT,
                effort_off="none",
            )
        return WireProtocol(
            provider=provider,
            thinking_style="openai_standard",
            max_tokens_field="max_completion_tokens",
            thinking_mode="unsupported",
        )

    if provider == "dashscope":
        return WireProtocol(
            provider=provider,
            thinking_style="dashscope",
            extra_on={"enable_thinking": True},
            extra_off={"enable_thinking": False},
            effort_location="thinking_budget",
        )

    if provider == "llamacpp":
        normalized = lower.replace("_", "-")
        if "qwen3" in normalized or "qwen-3" in normalized:
            return WireProtocol(
                provider=provider,
                thinking_style="llamacpp_qwen3",
                extra_on={"chat_template_kwargs": {"enable_thinking": True}},
                extra_off={"chat_template_kwargs": {"enable_thinking": False}},
                effort_off="none",
                effort_off_requires_config=True,
            )
        return WireProtocol(
            provider=provider,
            thinking_style="llamacpp_effort",
            effort_off="none",
            effort_off_requires_config=True,
        )

    if provider == "openai_compatible":
        return WireProtocol(
            provider=provider,
            thinking_style="generic_effort",
            effort_off="none",
            effort_off_requires_config=True,
        )

    raise ValueError(f"不支持的模型供应商: {provider}")


def compile_wire_payload(
    payload: dict[str, Any],
    *,
    config: BaseModelEndpointSettings,
    protocol: WireProtocol,
    enable_thinking: bool,
) -> dict[str, Any]:
    """按声明式 WireProtocol 将请求字典单点编译为目标厂商精确接受的请求载荷。"""
    compiled = dict(payload)

    # 1. 输出上限归一化：优先沿用单次调用覆写（如 .bind(max_tokens=...)），否则取端点配置。
    raw_max_tokens = compiled.pop("max_tokens", None)
    raw_max_completion = compiled.pop("max_completion_tokens", None)
    token_limit = (
        raw_max_tokens
        if raw_max_tokens is not None
        else raw_max_completion
        if raw_max_completion is not None
        else config.max_output_tokens
    )
    compiled[protocol.max_tokens_field] = token_limit

    # 2. 清理父类残留思考字段，由协议声明统一生成静态 extra_body 与 reasoning_effort。
    compiled.pop("reasoning_effort", None)
    call_extra = compiled.pop("extra_body", None)
    template_extra = protocol.extra_on if enable_thinking else protocol.extra_off
    protocol_extra: dict[str, Any] = copy.deepcopy(dict(template_extra)) if template_extra else {}

    effort = config.reasoning_effort
    if protocol.thinking_mode != "unsupported":
        if enable_thinking:
            if effort is not None:
                mapped = protocol.normalize_effort(effort)
                if protocol.effort_location == "top_level":
                    compiled["reasoning_effort"] = mapped
                elif protocol.effort_location == "chat_template_kwargs":
                    protocol_extra.setdefault("chat_template_kwargs", {})["reasoning_effort"] = mapped
                elif protocol.effort_location == "thinking_budget":
                    budget = max(128, min(int(token_limit), int(token_limit * _DASHSCOPE_BUDGET_RATIO[effort])))
                    protocol_extra["thinking_budget"] = budget
        elif protocol.effort_off is not None and (
            not protocol.effort_off_requires_config or effort is not None
        ):
            compiled["reasoning_effort"] = protocol.effort_off

    # 3. 采样参数策略：推理激活期按协议剥离或保留，并回填端点配置防止 SDK 静默清空 gpt-5* 温度。
    if protocol.is_thinking_active(enable_thinking) and protocol.sampling_in_thinking == "omit":
        compiled.pop("temperature", None)
        compiled.pop("top_p", None)
    else:
        if "temperature" not in compiled and config.temperature is not None:
            compiled["temperature"] = config.temperature
        if "top_p" not in compiled and config.top_p is not None:
            compiled["top_p"] = config.top_p

    # 4. 递归深度合并 extra_body：协议生成 < 单次调用覆写 < 配置显式 extra_body。
    merged_extra = protocol_extra
    if isinstance(call_extra, dict) and call_extra:
        merged_extra = _deep_merge_dicts(merged_extra, call_extra)
    if config.extra_body:
        merged_extra = _deep_merge_dicts(merged_extra, config.extra_body)
    if merged_extra:
        compiled["extra_body"] = merged_extra

    return compiled


def protocol_warnings(
    config: BaseModelEndpointSettings,
    *,
    default_thinking: bool | None = None,
) -> list[str]:
    """根据声明式 WireProtocol 返回模式条件剥离或枚举归一化的启动期告警。"""
    if not config.enabled:
        return []

    protocol = resolve_protocol(config)
    warnings: list[str] = []

    if protocol.sampling_in_thinking == "omit" and (
        config.temperature is not None or config.top_p is not None
    ):
        warnings.append(
            f"provider={config.provider} model={config.model} 在开启思考时按上游协议自动剥离 "
            "temperature / top_p（避免 400 或被忽略），非思考模式与摘要请求仍正常生效"
        )

    if config.reasoning_effort is not None:
        mapped = protocol.normalize_effort(config.reasoning_effort)
        if mapped != config.reasoning_effort:
            warnings.append(
                f"{protocol.thinking_style}（{config.model}）已将 "
                f"reasoning_effort={config.reasoning_effort!r} 映射为 {mapped!r}"
            )
        if default_thinking is False and protocol.off_downgrade_warning:
            warnings.append(protocol.off_downgrade_warning)

    return warnings


def format_wire_summary(
    payload: dict[str, Any],
    *,
    config: BaseModelEndpointSettings,
    protocol: WireProtocol,
    enable_thinking: bool,
) -> str:
    """将编译后的请求载荷压缩为单行无密钥诊断摘要，供启动日志与 DEBUG 追踪使用。"""
    parts = [
        f"provider={config.provider}",
        f"model={config.model}",
        f"style={protocol.thinking_style}",
        f"{protocol.max_tokens_field}={payload.get(protocol.max_tokens_field)}",
        f"thinking={'on' if enable_thinking else 'off'}",
    ]
    for field_name, label in (
        ("temperature", "temp"),
        ("top_p", "top_p"),
        ("reasoning_effort", "reasoning_effort"),
        ("seed", "seed"),
    ):
        if field_name in payload:
            parts.append(f"{label}={payload[field_name]}")
    if isinstance(payload.get("extra_body"), dict) and payload["extra_body"]:
        parts.append(f"extra_body=[{','.join(sorted(payload['extra_body']))}]")
    parts.append(f"timeout={config.timeout}s")
    return " ".join(parts)


def describe_endpoint_protocol(
    config: BaseModelEndpointSettings,
    *,
    enable_thinking: bool,
    overrides: dict[str, Any] | None = None,
) -> str:
    """在不发起网络请求的前提下预览端点生效后的 Wire 参数摘要。"""
    protocol = resolve_protocol(config)
    sample: dict[str, Any] = {}
    if config.temperature is not None:
        sample["temperature"] = config.temperature
    if config.top_p is not None:
        sample["top_p"] = config.top_p
    if config.seed is not None:
        sample["seed"] = config.seed
    if overrides:
        sample.update(overrides)
    compiled = compile_wire_payload(
        sample,
        config=config,
        protocol=protocol,
        enable_thinking=enable_thinking,
    )
    return format_wire_summary(
        compiled,
        config=config,
        protocol=protocol,
        enable_thinking=enable_thinking,
    )
