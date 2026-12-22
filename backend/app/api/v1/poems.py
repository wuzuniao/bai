"""古诗词公共只读接口（/api/v1/poems）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.db import get_db
from ...core.response import response_service
from ...services.poetry_service import poetry_service as svc

router = APIRouter(prefix="/poems", tags=["poems"])


@router.get("/random")
async def random_poem(db: AsyncSession = Depends(get_db)) -> dict:
    """首页随机取一首诗词（表间均等 + 表内等概率，全量文章不按长度过滤）。"""
    result = await svc.random_poem(db)
    if result is None:
        raise HTTPException(status_code=404, detail="暂无诗词")
    return response_service.ok(result)


@router.get("/by-book/{book_id}")
async def poem_by_book(book_id: int, db: AsyncSession = Depends(get_db)) -> dict:
    """按虚拟书 id 取回首页诗词（笔记页点击虚拟书卡片回首页展示用；0 为内置《无题》不落表）。"""
    result = await svc.poem_by_book_id(db, book_id)
    if result is None:
        raise HTTPException(status_code=404, detail="诗词不存在")
    return response_service.ok(result)
