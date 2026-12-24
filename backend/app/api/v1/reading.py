"""
阅读行为路由（/api/v1/reading）
--------------------------------------------------------------------------
- 阅读时长：前端按次结算上报（onHide/onUnload），服务端按东八区按日累加；
  上报确认后自动发放已达成的阅读档位奖励，发放时顺带自动签到（当日已签到静默跳过）
- 统计：书架统计卡与福利页的今日/累计分钟数
- 响应统一经 core/response.py 的 response_service 包装 {code, msg, data}
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ...core.db import get_db
from ...core.deps import get_current_user_id
from ...core.exceptions import BusinessError
from ...core.response import response_service
from ...schemas.reading import MinutesReport, RankingQuery, ReportQuery, SessionsReport
from ...services.reading_service import reading_service as svc
from ...services.reward_service import reward_service as reward_svc
from ...utils.logger import logger
from ...utils.timezone import TimezoneUtil

router = APIRouter(prefix="/reading", tags=["reading"])


@router.post("/minutes")
async def report_minutes(
    data: MinutesReport,
    user_id: int = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """单次阅读结算上报（跨零点会话以 0 点截断分日入账，按日封顶 1440 并经节奏校验）；
    随后自动发放今日已达成的阅读档位奖励（发放时顺带自动签到），今日之外的历史日增量
    回溯发放当日档位奖励（不含签到，签到保持今日口径）"""
    started = datetime.strptime(data.started_at, "%Y-%m-%d %H:%M:%S") if data.started_at else None
    stats, credited = await svc.add_minutes(db, user_id, data.minutes, started)
    auto_claimed: list = []
    checkin_result = None
    # auth 不可用时自动领取失败只记日志（本地时长已保存），下次上报按自然幂等键重试
    try:
        auto = await reward_svc.auto_claim_reached(db, user_id, stats["today_minutes"])
        auto_claimed = list(auto["claimed"])
        checkin_result = auto["checkin"]
    except Exception:
        logger.exception("阅读上报自动领取奖励失败（时长已保存，下次上报重试）user_id=%s", user_id)
    claimed = auto_claimed
    for day, mins in sorted(credited.items()):
        try:
            claimed.extend(await reward_svc.auto_claim_for_day(db, user_id, day, mins))
        except Exception:
            logger.exception(
                "阅读历史日档位自动领取失败（时长已保存）user_id=%s day=%s", user_id, day
            )
    return response_service.ok({**stats, "claimed": claimed, "checkin": checkin_result})


@router.post("/sessions")
async def report_sessions(
    data: SessionsReport,
    user_id: int = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """阅读会话流水批量上报（按书/时段明细账；书籍无效或超出日期窗口的条目跳过），返回落库条数"""
    return response_service.ok({"accepted": await svc.add_sessions(db, user_id, data)})


@router.get("/stats")
async def get_stats(
    user_id: int = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """今日与累计阅读分钟数"""
    return response_service.ok(await svc.get_stats(db, user_id))


@router.get("/report")
async def get_reading_report(
    params: ReportQuery = Depends(),
    user_id: int = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """阅读统计报告（周期指标/趋势分布/阅读最久书籍/时段分布综合报表）"""
    anchor_date = params.anchor if params.anchor is not None else TimezoneUtil.today()
    try:
        report = await svc.get_report(db, user_id, params.period, anchor_date)
    except BusinessError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return response_service.ok(report)


@router.get("/ranking")
async def get_reading_ranking(
    params: RankingQuery = Depends(),
    user_id: int = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """阅读时长排行（全体用户按周期内总时长降序分页，仅含有阅读记录的用户）"""
    anchor_date = params.anchor if params.anchor is not None else TimezoneUtil.today()
    try:
        ranking = await svc.get_ranking(
            db, params.period, anchor_date, params.page, params.page_size
        )
    except BusinessError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return response_service.ok(ranking)
