"""Chat 域自定义工具的统一入口。"""

from __future__ import annotations

from app.chat.tools.search import build_search_tools

__all__ = ["build_search_tools"]
