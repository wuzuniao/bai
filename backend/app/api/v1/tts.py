"""
腾讯云语音合成路由（/api/v1/tts）
--------------------------------------------------------------------------
- 全部接口需登录（微信小程序端语音播放仅要求登录，无会员限制、无配额预检）
- POST /credential：签发仅含 name/tts:TextToVoice 的最小权限 STS 临时凭证
  （按用户内存缓存复用，有效期 TTS_CRED_SECONDS=1800 秒）
- GET  /voices：基础/精品音色列表（后端持永久密钥代查 DescribeVoices 并进程级缓存 1 小时，
  接口不可用时回退内置基础/精品音色静态白名单）
- 响应统一经 core/response.py 的 response_service 包装 {code, msg, data}
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ...core.deps import get_current_payload
from ...core.response import response_service
from ...services.tts_service import tts_service as svc

router = APIRouter(prefix="/tts", tags=["tts"])


@router.post("/credential")
async def create_tts_credential(payload: dict = Depends(get_current_payload)) -> dict:
    """签发 STS 临时凭证（登录用户；按用户缓存复用，临近过期自动重取）"""
    user_id = int(payload["sub"])
    data = await svc.issue_credential(user_id)
    return response_service.ok(data)


@router.get("/voices")
async def list_tts_voices(_payload: dict = Depends(get_current_payload)) -> dict:
    """基础/精品音色列表（登录用户；进程级缓存 1 小时）"""
    return response_service.ok({"list": await svc.list_voices()})
