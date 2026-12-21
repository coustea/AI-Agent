"""统一 HTTP JSON 响应信封构造工具（对齐前端协议）。"""

from __future__ import annotations

from typing import Any

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

def ok(
    data: Any = None,
    message: str = "ok",
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """构造成功 JSON 响应（业务码 code=0，可附带响应头）。"""
    payload: dict[str, Any] = {"code": 0, "message": message}
    if data is not None:
        payload["data"] = jsonable_encoder(data)
    return JSONResponse(status_code=status_code, content=payload, headers=headers)


def fail(status_code: int, message: str) -> JSONResponse:
    """构造错误 JSON 响应（业务码统一为 `status_code * 100`）。"""
    return JSONResponse(
        status_code=status_code, content={"code": status_code * 100, "message": message}
    )
