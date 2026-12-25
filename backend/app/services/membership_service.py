"""
会员购买服务（微信小程序灵石支付通道，面向对象：MembershipService 类）
--------------------------------------------------------------------------
- 商品计价服务端真源：价格/时长/角色不可由前端传入（防篡改）；APP 端
  应用商店内购不经此流程
- 货币钱包已迁移至 auth：本服务只编排请求，auth 侧单事务完成
  扣灵石 + 授会员角色 + 落购买记录（失败整事务回滚，无需本地退款补偿）
- order_no 幂等：网络超时/服务端异常时用同一 order_no 重试，auth 不会重复扣币
"""

from __future__ import annotations

import uuid
from typing import Any

from ..core.auth_client import AuthServiceError, auth_client
from ..core.exceptions import BusinessError
from ..utils.logger import logger


class MembershipService:
    """会员购买服务（灵石支付 → auth 单事务扣灵石并授权）"""

    # 会员商品（黑铁会员月卡；与 member-pay 页灵石版文案一致，按月购买）
    MEMBERSHIP_ROLE_CODE = "iron"
    MONTH_DURATION_DAYS = 31  # 单月时长（天，按 31 天计）
    MONTH_PRICE_LINGSHI = 1  # 单月价格（灵石）
    MEMBERSHIP_CURRENCY = "lingshi"

    async def purchase_membership(self, user_id: int, months: int) -> dict[str, Any]:
        """
        灵石购买黑铁会员：调 auth 单事务扣灵石并授 iron 角色 months*31 天
        - auth 业务校验失败（灵石余额不足等）直接透传业务提示
        - 其他异常统一提示稍后重试（购买失败不会扣币，无需补偿退款）
        :return: {order_no, months, amount_lingshi, role_code, expires_at, balance}
        """
        duration_days = months * self.MONTH_DURATION_DAYS
        price_lingshi = months * self.MONTH_PRICE_LINGSHI
        order_no = f"bai-{uuid.uuid4().hex}"
        remark = f"黑铁会员月卡购买 ×{months}"

        try:
            grant = await auth_client.purchase_membership(
                user_id=user_id,
                role_code=self.MEMBERSHIP_ROLE_CODE,
                duration_days=duration_days,
                order_no=order_no,
                amount=float(price_lingshi),
                currency=self.MEMBERSHIP_CURRENCY,
                remark=remark,
            )
        except AuthServiceError as e:
            if e.business:
                raise BusinessError(e.message)
            logger.error(f"会员灵石购买失败（order_no={order_no}）：{e}")
            raise BusinessError("会员开通失败，请稍后重试")
        except Exception as e:
            logger.error(f"会员灵石购买异常（order_no={order_no}）：{e}")
            raise BusinessError("会员开通失败，请稍后重试")

        return {
            "order_no": order_no,
            "months": months,
            "amount_lingshi": price_lingshi,
            "role_code": grant.get("role_code", self.MEMBERSHIP_ROLE_CODE),
            "expires_at": grant.get("expires_at", ""),
            "balance": grant.get("balance")
            or {"lingshi": 0, "gold": 0, "silver": 0, "copper": 0},
        }


# 模块级单例
membership_service = MembershipService()
