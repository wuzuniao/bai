"""
字典查询 Pydantic 校验模型（校验逻辑集中本层，路由不散写）
--------------------------------------------------------------------------
- 文本经 SecuritySanitizer 清洗（控制/零宽字符剥离 + 长度收口），保留换行供分词
- 业务校验失败抛 ValueError（面向用户文案）→ 422/400 统一异常处理
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

from ..core.sanitizer import SecuritySanitizer


class DictionaryAnalyzeRequest(BaseModel):
    """划词查询请求（POST /dictionary/analyze）"""

    text: str = Field(min_length=1, max_length=200)

    @field_validator("text", mode="before")
    @classmethod
    def validate_text(cls, v: str) -> str:
        v = SecuritySanitizer.clean_text(v, max_length=200, multiline=True)
        if not v:
            raise ValueError("请输入要查询的文字")
        return v


class DictionaryConvertRequest(BaseModel):
    """简繁转换请求（POST /dictionary/convert；首页诗词卡片整卡内容最多约 2.4 万字）"""

    text: str = Field(min_length=1, max_length=50000)
    target: Literal["zh-Hans", "zh-Hant"]

    @field_validator("text", mode="before")
    @classmethod
    def validate_text(cls, v: str) -> str:
        v = SecuritySanitizer.clean_text(v, max_length=50000, multiline=True)
        if not v:
            raise ValueError("请输入要转换的文字")
        return v
