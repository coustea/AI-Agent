"""测试专用模型运行时替身：保存目录能力快照与用户 Key，不访问 ModelGate。"""

from __future__ import annotations

from app.agent.model.runtime import ModelCapabilities, ModelRuntime

_default_runtime: ModelRuntime | None = None


def set_default_model_runtime(runtime: ModelRuntime | None) -> None:
    """测试夹具专用：注册默认运行时，生产代码不得调用。"""
    global _default_runtime
    _default_runtime = runtime


def get_default_model_runtime() -> ModelRuntime:
    """测试夹具专用：读取默认运行时替身；生产路径不会调用。"""
    if _default_runtime is None:
        raise RuntimeError("测试默认模型运行时尚未安装")
    return _default_runtime


def clear_default_model_runtime() -> None:
    """测试夹具专用：清空默认运行时以隔离用例。"""
    global _default_runtime
    _default_runtime = None


def make_capabilities(
    *,
    inputs: tuple[str, ...] = ("text", "image"),
    supports_tools: bool = True,
    context_window: int = 204800,
    max_output_tokens: int = 32768,
    input_budget: int | None = None,
) -> ModelCapabilities:
    """构造默认或指定能力，供模型 profile 与能力分支测试使用。"""
    resolved_budget = (
        input_budget
        if input_budget is not None
        else max(1, int(context_window * 0.95) - max_output_tokens)
    )
    return ModelCapabilities(
        inputs=frozenset(inputs),
        supports_tools=supports_tools,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        input_budget=resolved_budget,
    )


def make_runtime(
    *,
    model: str = "test/model",
    api_key: str = "test-only",
    capabilities: ModelCapabilities | None = None,
) -> ModelRuntime:
    """构造单模型测试运行时；目录能力默认包含文本、图片与工具，可按用例覆盖。"""
    resolved = capabilities or make_capabilities()
    return ModelRuntime(model, api_key=api_key, catalog={model: resolved})
