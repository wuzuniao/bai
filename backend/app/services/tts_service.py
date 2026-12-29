"""
腾讯云语音合成（TTS）服务（微信小程序端 STS 临时凭证签发 + 基础/精品音色列表）
--------------------------------------------------------------------------
职责：
1. 签发仅含 name/tts:TextToVoice 的最小权限 STS 临时凭证（按用户内存缓存复用，提前刷新）；
2. 后端持永久密钥代查 DescribeVoices，过滤基础/精品音色并缓存（失败回退内置静态白名单）。

安全模型：永久密钥仅存 backend/.env（复制自 COS 子账号）；STS Policy 二次收窄到仅语音合成
（子账号 QcloudTTSFullAccess 权限在临时凭证上不生效）；凭证按用户缓存（有效期内同一用户
只签发一次，天然限制签发频率）；直连腾讯云无法按字数控制用量，后端不做配额/频次限制。
"""

from __future__ import annotations

import json
import time
from typing import Any

from ..core.config import settings
from ..core.exceptions import BusinessError
from ..core.tencent_api import TencentApiClient
from ..utils.logger import logger


class TtsService:
    """TTS 临时凭证签发与基础/精品音色列表（类封装 + 模块级单例）"""

    # 临时凭证提前失效余量（秒）：临近过期即重取，保证随后签出的凭证全程有效
    CRED_REFRESH_MARGIN: int = 120
    # 音色列表进程级缓存时长（秒）
    VOICES_CACHE_TTL: int = 3600
    # 音色列表接口参数与超时（DescribeVoices 必填 WebsiteType，实测返回较慢单独放宽超时）
    VOICES_WEBSITE_TYPE: int = 1
    VOICES_HTTP_TIMEOUT: float = 30.0
    # STS 临时身份名称（仅字母）与调用地域（GetFederationToken 的 X-TC-Region 必填）
    STS_NAME: str = "baiTts"
    STS_REGION: str = "ap-guangzhou"
    # TTS API 公共参数（服务 tts / 版本 2019-08-23 / 主机 tts.tencentcloudapi.com）
    TTS_HOST: str = "tts.tencentcloudapi.com"
    TTS_SERVICE: str = "tts"
    TTS_VERSION: str = "2019-08-23"

    # 基础/精品音色静态白名单（音色 ID，显示名称；来源腾讯云语音合成官方音色列表）
    STATIC_VOICES: list[tuple[int, str]] = [
        (1001, "智瑜"),
        (1002, "智聆"),
        (1003, "智美"),
        (1004, "智云"),
        (1005, "智莉"),
        (1008, "智琪"),
        (1009, "智芸"),
        (1010, "智华"),
        (1017, "智蓉"),
        (1018, "智靖"),
        (1050, "WeJack"),
        (1051, "WeRose"),
        (101001, "智瑜"),
        (101002, "智聆"),
        (101003, "智美"),
        (101004, "智云"),
        (101005, "智莉"),
        (101006, "智言"),
        (101008, "智琪"),
        (101009, "智芸"),
        (101010, "智华"),
        (101011, "智燕"),
        (101012, "智丹"),
        (101013, "智辉"),
        (101014, "智宁"),
        (101015, "智萌"),
        (101016, "智甜"),
        (101017, "智蓉"),
        (101018, "智靖"),
        (101019, "智彤"),
        (101020, "智刚"),
        (101021, "智瑞"),
        (101022, "智虹"),
        (101023, "智萱"),
        (101024, "智皓"),
        (101025, "智薇"),
        (101026, "智希"),
        (101027, "智梅"),
        (101028, "智洁"),
        (101029, "智凯"),
        (101030, "智柯"),
        (101031, "智奎"),
        (101032, "智芳"),
        (101033, "智蓓"),
        (101034, "智莲"),
        (101035, "智依"),
        (101040, "智川"),
        (101050, "WeJack"),
        (101051, "WeRose"),
    ]

    def __init__(self) -> None:
        # 临时凭证缓存：user_id -> (credential, expired_unix_ts)
        self._cred_cache: dict[int, tuple[dict[str, Any], int]] = {}
        # 音色列表缓存：(列表, expired_unix_ts)；列表内容只读共享，不按用户隔离
        self._voices_cache: tuple[list[dict[str, str]], int] | None = None

    def _require_config(self) -> None:
        if not (settings.TTS_SECRET_ID and settings.TTS_SECRET_KEY):
            raise RuntimeError("TTS 配置缺失（backend/.env 未配置 TTS_* 项）")

    @classmethod
    def _build_policy(cls) -> str:
        """STS 临时凭证 Policy：仅允许调用 TextToVoice（操作级接口 resource 恒为 *）"""
        policy = {
            "version": "2.0",
            "statement": [
                {
                    "effect": "allow",
                    "action": ["name/tts:TextToVoice"],
                    "resource": ["*"],
                }
            ],
        }
        return json.dumps(policy, separators=(",", ":"), ensure_ascii=False)

    async def issue_credential(self, user_id: int) -> dict[str, Any]:
        """签发 STS 临时凭证（按用户内存缓存复用；临近过期自动重取）"""
        cached = self._cred_cache.get(user_id)
        if cached and time.time() < cached[1] - self.CRED_REFRESH_MARGIN:
            return cached[0]
        self._require_config()
        resp_body = await TencentApiClient.post_json(
            host="sts.tencentcloudapi.com",
            service="sts",
            version="2018-08-13",
            action="GetFederationToken",
            secret_id=settings.TTS_SECRET_ID,
            secret_key=settings.TTS_SECRET_KEY,
            region=self.STS_REGION,
            payload={
                "Name": self.STS_NAME,
                "Policy": self._build_policy(),
                "DurationSeconds": settings.TTS_CRED_SECONDS,
            },
            fail_message="语音服务凭证暂不可用，请稍后重试",
            log_context=f"TTS STS 临时凭证换取（user_id={user_id}）",
        )
        cred = resp_body.get("Credentials") or {}
        expired = int(resp_body.get("ExpiredTime") or 0)
        secret_id = str(cred.get("TmpSecretId") or "")
        secret_key = str(cred.get("TmpSecretKey") or "")
        token = str(cred.get("Token") or "")
        if not secret_id or not secret_key or expired <= 0:
            raise BusinessError("语音服务凭证响应异常，请稍后重试")
        result: dict[str, Any] = {
            "secret_id": secret_id,
            "secret_key": secret_key,
            "token": token,
            "expired_time": expired,
        }
        self._cred_cache[user_id] = (result, expired)
        return result

    async def list_voices(self) -> list[dict[str, str]]:
        """基础/精品音色列表（DescribeVoices 查询 + 静态白名单过滤；失败回退静态白名单）"""
        cached = self._voices_cache
        if cached is not None and time.time() < cached[1]:
            return cached[0]
        voices = await self._fetch_voices()
        self._voices_cache = (voices, int(time.time()) + self.VOICES_CACHE_TTL)
        return voices

    async def _fetch_voices(self) -> list[dict[str, str]]:
        """查询 DescribeVoices 并只保留基础/精品音色（名称以远端返回优先，静态白名单兜底）；失败回退静态表（不抛错）"""
        if not (settings.TTS_SECRET_ID and settings.TTS_SECRET_KEY):
            return self._static_voices()
        try:
            resp_body = await TencentApiClient.post_json(
                host=self.TTS_HOST,
                service=self.TTS_SERVICE,
                version=self.TTS_VERSION,
                action="DescribeVoices",
                secret_id=settings.TTS_SECRET_ID,
                secret_key=settings.TTS_SECRET_KEY,
                payload={"WebsiteType": self.VOICES_WEBSITE_TYPE},
                timeout=self.VOICES_HTTP_TIMEOUT,
                fail_message="语音音色列表暂不可用",
                log_context="TTS DescribeVoices",
            )
        except BusinessError:
            return self._static_voices()
        name_map: dict[int, str] = {}
        raw_voices = resp_body.get("Voices")
        if isinstance(raw_voices, list):
            name_map.update(self._collect_voice_names(raw_voices))
        raw_categories = resp_body.get("CategoryVoiceList")
        if isinstance(raw_categories, list):
            for cat in raw_categories:
                if not isinstance(cat, dict):
                    continue
                sub = cat.get("VoiceList")
                if isinstance(sub, list):
                    for vid, name in self._collect_voice_names(sub).items():
                        if name or vid not in name_map:
                            name_map[vid] = name
        if len(name_map) == 0:
            logger.warning("TTS DescribeVoices 未返回可解析音色列表，回退内置基础/精品音色白名单")
            return self._static_voices()
        # 只列基础/精品：以静态白名单为集合（远端返回的大模型/超自然等一律剔除），名称以远端为准
        out: list[dict[str, str]] = []
        for vid, static_name in self.STATIC_VOICES:
            remote_name = name_map.get(vid, "")
            out.append({"id": str(vid), "name": remote_name or static_name})
        return out

    @staticmethod
    def _collect_voice_names(items: list[Any]) -> dict[int, str]:
        """从 DescribeVoices 音色项列表提取 VoiceType → VoiceName（兼容 VoiceId/Name 字段）"""
        name_map: dict[int, str] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_id: Any = item.get("VoiceType")
            if raw_id is None:
                raw_id = item.get("VoiceId")
            try:
                vid = int(raw_id)
            except (TypeError, ValueError):
                continue
            raw_name: Any = item.get("VoiceName")
            if raw_name is None:
                raw_name = item.get("Name")
            name_map[vid] = str(raw_name).strip() if raw_name else ""
        return name_map

    @classmethod
    def _static_voices(cls) -> list[dict[str, str]]:
        return [{"id": str(vid), "name": name} for vid, name in cls.STATIC_VOICES]


# 模块级单例（路由层经 tts_service 消费，勿导入模块本身）
tts_service = TtsService()
