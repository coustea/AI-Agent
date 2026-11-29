"""Chat 域自定义中间件的共享工具。"""

from __future__ import annotations

from typing import Annotated, get_args, get_origin, get_type_hints

from langchain.agents.middleware.types import AgentMiddleware, PrivateStateAttr


def collect_private_state_keys(middleware: list[AgentMiddleware]) -> frozenset[str]:
    """收集本次实际装配的中间件中标记为私有隔离的状态字段。

    Args:
        middleware: 本轮主代理实际装配的中间件列表。

    Returns:
        不应传递给子代理、也不应从子代理回传的状态字段名。

    Note:
        框架 0.7.38 只在私有模块 `deepagents.middleware._state` 中提供同类函数，
        因此这里按公开状态标记自行遍历，避免依赖私有导入路径。
    """
    keys: set[str] = set()
    for item in middleware:
        for key, annotation in get_type_hints(item.state_schema, include_extras=True).items():
            if _has_private_marker(annotation):
                keys.add(key)
    return frozenset(keys)


def _has_private_marker(annotation: object) -> bool:
    """判断类型注解是否在任意嵌套层级携带 `PrivateStateAttr` 标记。"""
    origin = get_origin(annotation)
    if origin is Annotated:
        return any(meta is PrivateStateAttr for meta in get_args(annotation)[1:])
    if origin is not None:
        return any(_has_private_marker(arg) for arg in get_args(annotation))
    return False
