"""
腾讯云 API 3.0 通用调用（TC3-HMAC-SHA256 签名，面向对象：TencentApiClient 类）
--------------------------------------------------------------------------
职责：统一封装腾讯云 API 3.0 的 TC3-HMAC-SHA256 签名与 JSON POST 调用，
供 CosService（STS GetFederationToken）与 TtsService（STS / TTS 接口）复用。
约束：永久密钥仅由调用方从 backend/.env 读取后传入，本类不落盘、不打印密钥。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from ..utils.logger import logger
from .exceptions import BusinessError


class TencentApiClient:
    """腾讯云 API 3.0 JSON POST 客户端（TC3-HMAC-SHA256）"""

    # HTTP 调用超时（秒）
    HTTP_TIMEOUT: float = 10.0

    @staticmethod
    def sha256_hex(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    @classmethod
    async def post_json(
        cls,
        *,
        host: str,
        service: str,
        version: str,
        action: str,
        secret_id: str,
        secret_key: str,
        payload: dict[str, Any],
        fail_message: str,
        log_context: str,
        region: str = "",
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """
        发起一次腾讯云 API 3.0 JSON POST 请求
        :param timeout: 单次请求超时（秒）；缺省用 HTTP_TIMEOUT（音色列表等慢接口可单独放宽）
        :return: Response 内层 dict（Error 非空时已抛 BusinessError）
        :raises BusinessError: 网络/HTTP 失败或 Response.Error 非空（对外文案 fail_message）
        """
        now = int(time.time())
        date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        # TC3 规范请求（POST JSON：content-type + host 两头参与签名）
        canonical_request = "\n".join(
            [
                "POST",
                "/",
                "",
                f"content-type:application/json\nhost:{host}\n",
                "content-type;host",
                cls.sha256_hex(body),
            ]
        )
        string_to_sign = "\n".join(
            [
                "TC3-HMAC-SHA256",
                str(now),
                f"{date}/{service}/tc3_request",
                cls.sha256_hex(canonical_request.encode("utf-8")),
            ]
        )
        k_date = hmac.new(
            ("TC3" + secret_key).encode("utf-8"), date.encode("utf-8"), hashlib.sha256
        ).digest()
        k_signing = hmac.new(
            hmac.new(k_date, service.encode("utf-8"), hashlib.sha256).digest(),
            b"tc3_request",
            hashlib.sha256,
        ).digest()
        signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        headers = {
            "Content-Type": "application/json",
            "X-TC-Action": action,
            "X-TC-Version": version,
            "X-TC-Timestamp": str(now),
            "Authorization": (
                f"TC3-HMAC-SHA256 Credential={secret_id}/{date}/{service}/tc3_request, "
                f"SignedHeaders=content-type;host, Signature={signature}"
            ),
        }
        if region:
            headers["X-TC-Region"] = region

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(
                    f"https://{host}/",
                    content=body,
                    headers=headers,
                    timeout=timeout if timeout is not None else cls.HTTP_TIMEOUT,
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as e:
            logger.warning(f"{log_context} 请求失败：{e}")
            raise BusinessError(fail_message)

        resp_body = data.get("Response") or {}
        err = resp_body.get("Error")
        if err:
            logger.warning(
                f"{log_context} 返回错误：{err.get('Code')} {err.get('Message')}"
            )
            raise BusinessError(fail_message)
        return resp_body
