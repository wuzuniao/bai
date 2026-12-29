from fastapi import APIRouter

from . import activity, books, cos, dictionary, membership, poems, preferences, reading, share_covers, tts, users

# v1 接口聚合路由（main.py 挂载于 /api/v1 前缀）
router = APIRouter()
router.include_router(users.router)
router.include_router(books.router)
router.include_router(reading.router)
router.include_router(preferences.router)
router.include_router(activity.router)
router.include_router(membership.router)
router.include_router(cos.router)
router.include_router(share_covers.router)
router.include_router(dictionary.router)
router.include_router(poems.router)
router.include_router(tts.router)
