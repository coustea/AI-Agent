"""统一 HTTP 响应信封与 SSE 传输编码工具（对齐前端协议）。"""

from __future__ import annotations

from typing import Any

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

def ok(data: Any = None, message: str = "ok", status_code: int = 200) -> JSONResponse:
    """构造成功 JSON 响应（业务码 code=0）。"""
    payload: dict[str, Any] = {"code": 0, "message": message}
    if data is not None:
        payload["data"] = jsonable_encoder(data)
    return JSONResponse(status_code=status_code, content=payload)


def fail(status_code: int, message: str) -> JSONResponse:
    """构造错误 JSON 响应（业务码统一为 `status_code * 100`）。"""
    return JSONResponse(
        status_code=status_code, content={"code": status_code * 100, "message": message}
    )
