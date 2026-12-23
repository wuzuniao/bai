"""云端同步接口校验模型（COS 书籍直传/下载/删除）"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

from ..core.sanitizer import SecuritySanitizer
from .reading import BookFormats


class CloudBookRequest(BaseModel):
    """云端同步书籍参数（书名 + 格式；对象 key 由服务端按用户目录拼装，前端不可传路径）

    size 仅上传签发预签名 URL 时使用（前端读取的本地字节数，供云接口配额预检；
    旧客户端缺省 0 兼容）。
    """

    title: str
    format: str
    size: int | None = Field(default=None, ge=0, le=5 * 1024**3, description="上传书籍大小（字节）")

    @field_validator("title", mode="before")
    @classmethod
    def validate_title(cls, v: str) -> str:
        v = SecuritySanitizer.clean_text(v, max_length=200)
        if not v:
            raise ValueError("书名不能为空")
        return v

    @field_validator("format", mode="before")
    @classmethod
    def validate_format(cls, v: str) -> str:
        v = SecuritySanitizer.clean_text(v, max_length=10).lower()
        if v not in [item.lower() for item in BookFormats.SUPPORTED]:
            raise ValueError("仅支持 " + " / ".join(item.lower() for item in BookFormats.SUPPORTED) + " 格式书籍同步")
        return v
