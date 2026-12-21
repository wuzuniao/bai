"""
字典查询路由（/api/v1/dictionary）
--------------------------------------------------------------------------
- POST /analyze：划词分析（自动提取歇后语/谚语/惯用语/成语，剩余按单字；返回多字典卡片）
- POST /convert：简繁转换查询（按目标字体转换卡片文本，只读不改数据）
- GET  /sources：字典来源与授权/使用说明（帮助卡片数据）
- GET  /glyphs/{source_code}?token=...：按来源与占位符取原版字形图（GIF/PNG/JPG 二进制）
- 只读公共接口：不依赖登录态（未登录也可查字典）；JSON 响应经 response_service 包装，字形图直接回二进制
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.db import get_db
from ...core.response import response_service
from ...schemas.dictionary import DictionaryAnalyzeRequest, DictionaryConvertRequest
from ...services.dictionary_service import dictionary_service as svc

router = APIRouter(prefix="/dictionary", tags=["dictionary"])


@router.post("/analyze")
async def analyze_dictionary(
    data: DictionaryAnalyzeRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """划词分析：返回按词条分组的简繁多字典卡片"""
    result = await svc.analyze(db, data.text)
    return response_service.ok(result)


@router.post("/convert")
async def convert_dictionary_script(data: DictionaryConvertRequest) -> dict:
    """简繁转换查询：按目标字体转换文本（只读查询，不修改任何数据）"""
    result = svc.convert_script(data.text, data.target)
    return response_service.ok({"text": result})


@router.get("/sources")
async def list_dictionary_sources(
    db: AsyncSession = Depends(get_db),
) -> dict:
    """字典来源与授权说明（帮助卡片）"""
    result = await svc.list_sources(db)
    return response_service.ok(result)


@router.get("/glyphs/{source_code}")
async def get_dictionary_glyph(
    source_code: str,
    token: str = Query(..., min_length=1, max_length=128),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """原版字形图（按来源+原文占位符查询，返回原始二进制）"""
    glyph = await svc.get_glyph(db, source_code, token)
    if glyph is None:
        raise HTTPException(status_code=404, detail="字形不存在")
    return Response(
        content=glyph.data,
        media_type=glyph.mime_type or "application/octet-stream",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )
