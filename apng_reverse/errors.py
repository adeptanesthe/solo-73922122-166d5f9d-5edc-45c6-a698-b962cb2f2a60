"""APNG 解析/生成过程中所有可定位的错误。

错误同时携带机器可读的 ``code`` 与人类可读的中文说明，以及出错位置
（文件字节偏移、块类型、帧序号等），供 API 层返回 400 JSON。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


# 错误码常量
BAD_SIGNATURE = "BAD_SIGNATURE"
TRUNCATED = "TRUNCATED"
CRC_MISMATCH = "CRC_MISMATCH"
RECT_OUT_OF_BOUNDS = "RECT_OUT_OF_BOUNDS"
UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
INVALID_STRUCTURE = "INVALID_STRUCTURE"
IMAGE_DATA_CORRUPT = "IMAGE_DATA_CORRUPT"
FRAME_COUNT_MISMATCH = "FRAME_COUNT_MISMATCH"
REQUEST_TOO_LARGE = "REQUEST_TOO_LARGE"
STORAGE_LIMIT = "STORAGE_LIMIT"
BAD_REQUEST = "BAD_REQUEST"
INTERNAL = "INTERNAL"


@dataclass
class APNGError(Exception):
    """带位置信息的 APNG 处理错误。"""

    code: str
    message: str
    offset: Optional[int] = None
    chunk: Optional[str] = None
    detail: Optional[str] = None
    extra: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:  # pragma: no cover - 调试用
        loc = []
        if self.chunk:
            loc.append(self.chunk)
        if self.offset is not None:
            loc.append(f"offset={self.offset}")
        prefix = f"[{self.code}]" + (f" ({', '.join(loc)})" if loc else "")
        return f"{prefix} {self.message}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "offset": self.offset,
            "chunk": self.chunk,
            "detail": self.detail,
            **self.extra,
        }
