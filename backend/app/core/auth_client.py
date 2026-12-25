"""
auth 服务客户端（bai → auth 服务间通信封装，面向对象：AuthClient 类 + 模块级单例）
--------------------------------------------------------------------------
数据库彻底拆分后，bai 不直连用户库（用户库归 auth 服务专属），
用户相关信息一律经本客户端调用 auth 服务的 /internal/* 接口获取
（HTTPS 域名传输 + X-Service-Token）。

职责清单：
1. JWKS 公钥管理：启动/未知 kid 时拉取 /.well-known/jwks.json，
   磁盘（backend/.jwks_cache.json）+ 内存双缓存；auth 不可达时用上次缓存继续验签
2. 令牌撤销增量同步：GET /internal/revocations?since=<水位>（后台每
   REVOCATION_SYNC_INTERVAL_SECONDS 秒拉取；进程重启/首次运行回填 3 天
   = access_token TTL 上限），每请求经 is_revoked(user_id, iat) 本地比对，
   零网络调用
3. （已下线）账号删除上报/合并协同：账号别名与合并改造（2026-10-01）后，账号合并与
   删号标记完全收敛在 auth 内部，业务库残留数据永久接受，撤销增量按本项目认识的
   identity id 比对
4. 货币钱包与会员灵石购买：余额/今日已获查询、铜币入账（签到/阅读，自然幂等键）、
   会员灵石购买单事务（扣灵石 + 授权 + 落购买记录）均经 auth /internal/currency/*
   与 /internal/membership/purchase 完成；auth 不可用时余额展示降级由前端保留上次值

说明：邮箱/openid 查询依赖具体业务数据，待 bai 业务功能落地后按需扩展。

性能原则（与 yao 一致）：access_token 有效期内纯本地 RS256 验签，
不逐请求调用 auth；撤销窗口 ≈ 同步间隔（默认 300 秒，.env 可调）。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import jwt as pyjwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

from ..utils.logger import logger
from ..utils.timezone import TimezoneUtil
from .config import settings


class AuthServiceError(Exception):
    """auth 服务调用异常（business=True 表示 auth 返回的业务校验错误，如灵石余额不足）"""

    def __init__(self, message: str, business: bool = False, status: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.business = business
        self.status = status


class AuthClient:
    """auth 服务间通信客户端（JWKS 公钥管理 / 撤销增量同步 / 服务间写调用）"""

    # JWKS 磁盘缓存路径（backend/.jwks_cache.json，已加入 .gitignore）
    JWKS_CACHE_PATH = Path(__file__).resolve().parent.parent.parent / ".jwks_cache.json"

    # 撤销增量首轮回填窗口（天）= access_token 最大 TTL（重启后补齐漏拉的撤销记录）
    REVOCATION_BACKFILL_DAYS: int = 3

    # HTTP 调用超时（秒）
    HTTP_TIMEOUT: float = 10.0

    # 货币余额/汇总读取超时（秒）：auth 不可用时尽快降级，避免活动页长时间等待
    CURRENCY_SUMMARY_TIMEOUT: float = 5.0

    def __init__(self) -> None:
        # 内存缓存：kid -> RSAPublicKey 公钥对象
        self._jwks_keys: dict[str, Any] = {}
        # 撤销同步状态（进程内存）：
        # - _revocations：{user_id: 撤销时刻 Unix 时间戳}（本地比对 iat 用）
        # - _revocation_watermark：增量拉取水位（auth 返回的服务器当前时间 ISO 字符串）
        self._revocations: dict[int, float] = {}
        self._revocation_watermark: str | None = None
        # 复用长连接 HTTP 客户端（连接池化：撤销同步/用户名解析/会员授权共享
        # TCP+TLS 会话，免每次调用重建连接）；应用关闭时经 aclose 释放
        self._http = httpx.AsyncClient(timeout=self.HTTP_TIMEOUT)

    async def aclose(self) -> None:
        """释放 HTTP 连接池（应用关闭时由 lifespan 调用）"""
        await self._http.aclose()

    # ==================== HTTP 基础 ====================

    @staticmethod
    def _auth_url(path: str) -> str:
        """拼接 auth 服务完整地址（代码零硬编码地址，全部走 .env 配置）"""
        return f"{settings.AUTH_BASE_URL.rstrip('/')}{path}"

    @staticmethod
    def _service_headers() -> dict[str, str]:
        """服务间通信请求头（X-Service-Token，与 auth 服务 .env 配置相同值）"""
        return {"X-Service-Token": settings.AUTH_SERVICE_TOKEN}

    async def _get_json(self, path: str, params: dict | None = None) -> dict:
        """调用 auth 服务 GET 接口并返回 JSON（非 2xx 抛异常由调用方降级处理）"""
        resp = await self._http.get(
            self._auth_url(path),
            params=params,
            headers=self._service_headers(),
        )
        resp.raise_for_status()
        return resp.json()

    async def _post_json(
        self, path: str, json_body: dict | None = None, timeout: float | None = None
    ) -> dict:
        """调用 auth 服务 POST 接口并返回 JSON（非 2xx 抛异常由调用方处理）"""
        resp = await self._http.post(
            self._auth_url(path),
            json=json_body or {},
            headers=self._service_headers(),
            timeout=timeout if timeout is not None else self.HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def _extract_error_detail(resp: httpx.Response) -> str:
        """解析 auth 错误响应 detail（字符串或 Pydantic 校验错误数组）为可读文案"""
        try:
            body = resp.json()
        except Exception:
            return f"auth 服务响应异常（{resp.status_code}）"
        detail = body.get("detail") if isinstance(body, dict) else None
        if isinstance(detail, str) and detail:
            return detail
        if isinstance(detail, list):
            msgs = [
                str(item.get("msg"))
                for item in detail
                if isinstance(item, dict) and item.get("msg")
            ]
            if msgs:
                return "；".join(msgs)
        msg = body.get("msg") if isinstance(body, dict) else None
        if isinstance(msg, str) and msg:
            return msg
        return f"auth 服务响应异常（{resp.status_code}）"

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
        timeout: float | None = None,
    ) -> dict:
        """调用 auth 内部接口：网络异常、4xx/5xx 与 code!=0 抛出带业务标记的 AuthServiceError"""
        try:
            resp = await self._http.request(
                method,
                self._auth_url(path),
                params=params,
                json=json_body if method != "GET" else None,
                headers=self._service_headers(),
                timeout=timeout if timeout is not None else self.HTTP_TIMEOUT,
            )
        except httpx.HTTPError as e:
            raise AuthServiceError(f"auth 服务不可用：{e}") from e
        if resp.status_code >= 400:
            detail = self._extract_error_detail(resp)
            raise AuthServiceError(
                detail,
                business=resp.status_code in (400, 404, 409, 422),
                status=resp.status_code,
            )
        try:
            data = resp.json()
        except Exception as e:
            raise AuthServiceError(f"auth 响应解析失败：{e}", status=resp.status_code) from e
        if data.get("code") != 0:
            raise AuthServiceError(str(data.get("msg") or "auth 服务返回错误"))
        return data

    # ==================== JWKS 公钥管理 ====================

    def _load_jwks_from_disk(self) -> bool:
        """
        从磁盘缓存加载 JWKS 公钥（auth 不可达时的验签兜底；公钥非机密）
        :return: 是否加载成功
        """
        try:
            if not self.JWKS_CACHE_PATH.exists():
                return False
            data = json.loads(self.JWKS_CACHE_PATH.read_text(encoding="utf-8"))
            keys = {}
            for jwk in data.get("keys", []):
                keys[jwk["kid"]] = pyjwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(jwk))
            if not keys:
                return False
            self._jwks_keys = keys
            return True
        except Exception as e:
            logger.warning(f"加载 JWKS 磁盘缓存失败：{e}")
            return False

    def _save_jwks_to_disk(self, data: dict) -> None:
        """将 JWKS 原始响应写入磁盘缓存（写入失败仅告警，不影响内存缓存）"""
        try:
            self.JWKS_CACHE_PATH.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception as e:
            logger.warning(f"写入 JWKS 磁盘缓存失败：{e}")

    async def fetch_jwks(self) -> bool:
        """
        拉取 auth 服务 JWKS 公钥集，更新内存 + 磁盘双缓存
        - 进程启动时调用一次；遇未知 kid 时重拉（支持 auth 密钥轮换）
        :return: 是否拉取成功
        """
        try:
            data = await self._get_json("/.well-known/jwks.json")
        except Exception as e:
            logger.warning(f"拉取 JWKS 失败：{e}")
            # 拉取失败：尝试磁盘缓存兜底（auth 不可达时用上次缓存公钥继续验签）
            if not self._jwks_keys:
                if self._load_jwks_from_disk():
                    logger.info("已回退到 JWKS 磁盘缓存继续验签")
                    return True
            return False
        keys = {}
        for jwk in data.get("keys", []):
            try:
                keys[jwk["kid"]] = pyjwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(jwk))
            except Exception as e:
                logger.warning(f"JWKS 公钥解析失败 kid={jwk.get('kid')}：{e}")
        if not keys:
            logger.warning("JWKS 响应中无有效公钥")
            return False
        self._jwks_keys = keys
        self._save_jwks_to_disk(data)
        logger.info(f"JWKS 已更新（{len(keys)} 把公钥）")
        return True

    def get_public_key(self, kid: str | None) -> RSAPublicKey | None:
        """
        按 kid 获取公钥（内存缓存命中）
        :param kid: JWT header 中的 key id
        :return: 公钥对象；内存未命中时尝试磁盘缓存；仍无则返回 None（调用方触发重拉）
        """
        if kid and kid in self._jwks_keys:
            return self._jwks_keys[kid]
        if not self._jwks_keys:
            self._load_jwks_from_disk()
            return self._jwks_keys.get(kid) if kid else None
        return None

    # ==================== 令牌撤销增量同步 ====================

    @staticmethod
    def _parse_shanghai_iso(value: str) -> float | None:
        """
        解析 auth 返回的 ISO 时间字符串为 Unix 时间戳
        - 带时区（Z / +08:00）按其时区；无时区按上海时区（与 auth 侧约定一致）
        """
        try:
            dt = datetime.fromisoformat(value.strip())
        except (ValueError, AttributeError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TimezoneUtil.SHANGHAI_TZ)
        return dt.timestamp()

    async def pull_revocations(self) -> int:
        """
        拉取令牌撤销增量并合并本地状态（后台循环每 REVOCATION_SYNC_INTERVAL_SECONDS 秒调用）
        - 首次运行/进程重启：水位回填 3 天（= access_token TTL 上限，补齐宕机期间漏拉记录）
        - 拉取失败保留旧水位，下一轮重试（容忍 auth 短暂不可达）
        :return: 本轮新增/更新的撤销记录数
        """
        if self._revocation_watermark is None:
            since = (TimezoneUtil.now() - timedelta(days=self.REVOCATION_BACKFILL_DAYS)).isoformat()
        else:
            since = self._revocation_watermark
        try:
            data = await self._get_json("/internal/revocations", params={"since": since})
        except Exception as e:
            logger.warning(f"拉取令牌撤销增量失败：{e}")
            return 0

        payload = data.get("data") or {}
        added = 0
        for item in payload.get("items", []):
            user_id = item.get("user_id")
            ts = self._parse_shanghai_iso(item.get("revoked_at", ""))
            if user_id is None or ts is None:
                continue
            # 同一用户多次撤销取最新时刻
            if ts > self._revocations.get(user_id, 0.0):
                self._revocations[user_id] = ts
                added += 1
        watermark = payload.get("watermark")
        if watermark:
            self._revocation_watermark = watermark
        return added

    def is_revoked(self, user_id: int, iat: int) -> bool:
        """
        本地比对令牌是否已被撤销（每请求零网络调用）
        :param user_id: 用户ID（令牌 sub）
        :param iat: 令牌签发时间 Unix 时间戳
        :return: iat 早于该用户最新撤销时刻 → 已撤销
        """
        revoked_before = self._revocations.get(user_id)
        return revoked_before is not None and iat < revoked_before

    # ==================== 用户信息查询（服务间读调用） ====================

    async def get_usernames(self, user_ids: list[int]) -> dict[int, str]:
        """
        批量查询用户名（GET /internal/users?ids=1,2,3；入参别名解析，资料取属主行）
        :param user_ids: 本项目认识的 identity id 列表（上限 100，排行按页查询天然满足）
        :return: {入参 id: 属主用户名}；不存在的 id 不在返回中（调用方以缺席判定）
        :raises RuntimeError: auth 业务错误或网络异常（由调用方决定降级行为）
        """
        if not user_ids:
            return {}
        data = await self._get_json(
            "/internal/users", params={"ids": ",".join(str(uid) for uid in user_ids)}
        )
        if data.get("code") != 0:
            raise RuntimeError(f"auth 批量查询用户名失败：{data.get('msg', '未知错误')}")
        items = (data.get("data") or {}).get("items") or []
        result: dict[int, str] = {}
        for item in items:
            uid = item.get("id")
            if uid is not None:
                result[int(uid)] = str(item.get("username") or "")
        return result

    # ==================== 货币钱包与会员灵石购买（服务间调用） ====================

    async def get_currency_summary(self, user_id: int) -> dict:
        """查询共享钱包余额与今日已获铜币（GET /internal/currency/summary）

        :return: {balance: {lingshi, gold, silver, copper}, today_gained_copper}
        :raises AuthServiceError: auth 业务错误/不可用（由调用方决定降级）
        """
        data = await self._request_json(
            "GET",
            "/internal/currency/summary",
            params={"client_id": settings.AUTH_CLIENT_ID, "user_id": user_id},
            timeout=self.CURRENCY_SUMMARY_TIMEOUT,
        )
        return data.get("data") or {}

    async def credit_coins(self, user_id: int, items: list[dict]) -> dict:
        """请求 auth 入账（POST /internal/currency/credit，items 支持 1~N 条，逐条幂等）

        :param items: [{coin_type, amount, source, source_id, remark, idempotency_key}]
        :return: {balance, today_gained_copper, items: [{idempotency_key, duplicated, ...}]}
        :raises AuthServiceError: auth 业务错误/不可用
        """
        data = await self._request_json(
            "POST",
            "/internal/currency/credit",
            json_body={
                "client_id": settings.AUTH_CLIENT_ID,
                "user_id": user_id,
                "items": items,
            },
        )
        return data.get("data") or {}

    async def purchase_membership(
        self,
        user_id: int,
        role_code: str,
        duration_days: int,
        order_no: str,
        amount: float,
        currency: str,
        remark: str = "",
    ) -> dict:
        """请求 auth 会员灵石购买（POST /internal/membership/purchase，单事务扣灵石+授权）

        - 网络/服务端异常时用同一 order_no 重试一次（auth 按订单号幂等，不会重复扣币）
        - auth 业务校验失败（如灵石余额不足）不重试，直接抛出 business=True 的异常
        :return: {duplicated, role_code, expires_at, balance}
        """
        payload = {
            "user_id": user_id,
            "role_code": role_code,
            "duration_days": duration_days,
            "client_id": settings.AUTH_CLIENT_ID,
            "order_no": order_no,
            "amount": amount,
            "currency": currency,
            "remark": remark,
        }
        for attempt in range(2):
            try:
                data = await self._request_json(
                    "POST", "/internal/membership/purchase", json_body=payload
                )
                return data.get("data") or {}
            except AuthServiceError as e:
                if e.business or attempt == 1:
                    raise
            await asyncio.sleep(0.2)
        raise AuthServiceError("auth 服务不可用")

    # ==================== 云接口配额预检（服务间调用，fail-open） ====================

    async def reserve_cloud_quota(self, user_id: int, metric_code: str, amount: int) -> dict | None:
        """
        请求 auth 预检并登记在途预占（POST /internal/cloud-quota/reserve）
        - 用于 COS 上传（cos_storage）/下载（cos_download）前置拦截
        - 任何异常/超时/非 0 响应返回 None，由调用方 fail-open 放行并记日志
        :return: auth data（{allowed, message, ...}）；失败返回 None
        """
        try:
            data = await self._post_json(
                "/internal/cloud-quota/reserve",
                {
                    "client_id": settings.AUTH_CLIENT_ID,
                    "user_id": user_id,
                    "metric_code": metric_code,
                    "amount": max(int(amount), 0),
                },
                timeout=settings.AUTH_QUOTA_TIMEOUT_SECONDS,
            )
        except Exception as e:
            logger.warning(
                f"云接口配额预检失败（fail-open 放行）metric={metric_code} user_id={user_id}：{e}"
            )
            return None
        if data.get("code") != 0:
            logger.warning(
                f"云接口配额预检返回异常（fail-open 放行）metric={metric_code} "
                f"user_id={user_id}：{data.get('msg', '未知错误')}"
            )
            return None
        return data.get("data") or {"allowed": True}


# 模块级单例（全项目经 auth_client 使用）
auth_client = AuthClient()
