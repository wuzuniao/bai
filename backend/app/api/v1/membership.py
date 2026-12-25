"""
会员购买路由（/api/v1/membership）
--------------------------------------------------------------------------
- purchase：灵石购买黑铁会员（微信小程序灵石支付通道；按月购买 1~12 个月）
- 计价服务端真源（1 灵石/月、单月按 31 天计），前端仅传月数不可传价格；APP 端
  应用商店内购不经此端点
- auth 单事务扣灵石并授权，业务规则错误由服务层抛 BusinessError，此处统一转 400
- 响应统一经 core/response.py 的 response_service 包装 {code, msg, data}
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from ...core.deps import get_current_user_id
from ...core.exceptions import BusinessError
from ...core.response import response_service
from ...schemas.membership import MembershipPurchaseRequest
from ...services.membership_service import membership_service as svc

router = APIRouter(prefix="/membership", tags=["membership"])


@router.post("/purchase")
async def purchase(
    data: MembershipPurchaseRequest,
    user_id: int = Depends(get_current_user_id),
) -> dict:
    """灵石购买黑铁会员（auth 单事务扣灵石并授权；余额不足等返回 400）"""
    try:
        return response_service.ok(await svc.purchase_membership(user_id, data.months))
    except BusinessError as e:
        raise HTTPException(status_code=400, detail=str(e))
