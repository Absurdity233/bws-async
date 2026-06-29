"""预约相关接口客户端。基于 httpx.AsyncClient,所有任务共享同一个 client(复用连接池)。"""
from __future__ import annotations

from typing import Any, Dict, Optional

import httpx

from .config import Config
from .errors import APIError
from .utils import build_headers


class ReserveClient:
    """封装预约相关接口。每个实例对应一个登录态。"""

    def __init__(self, config: Config, cookie: str) -> None:
        self.config = config
        self.cookie = cookie
        self._headers = build_headers(cookie, config.referer)
        # http2 + 共享连接池;限制总连接数避免被风控
        limits = httpx.Limits(max_connections=32, max_keepalive_connections=16)
        self._client = httpx.AsyncClient(
            http2=True,
            limits=limits,
            timeout=httpx.Timeout(config.request_timeout),
            headers=self._headers,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "ReserveClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    async def get_nav(self) -> Dict[str, str]:
        resp = await self._client.get(self.config.endpoints.nav)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise APIError(int(data.get("code", -1)), str(data.get("message") or "nav 失败"), data)
        user = data.get("data") or {}
        return {
            "mid": str(user.get("mid") or "未知UID"),
            "uname": str(user.get("uname") or "未知昵称"),
        }

    async def get_reserve_info(self, csrf: str, reserve_type: int) -> Dict[str, Any]:
        params = {
            "csrf": csrf,
            "reserve_date": ",".join(self.config.act_days),
            "reserve_type": reserve_type,
            "year": self.config.year,
        }
        resp = await self._client.get(self.config.endpoints.reserve_info, params=params)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise APIError(
                int(data.get("code", -1)),
                f"reserve/info type={reserve_type} 失败",
                data,
            )
        return data.get("data") or {}

    async def post_reserve(
        self,
        reserve_id: int,
        ticket_no: str,
        csrf: str,
        *,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """提交预约。调用者负责处理 code。

        timeout: 单次请求超时(秒),默认走 client 的全局 timeout。
        """
        payload = {
            "inter_reserve_id": reserve_id,
            "ticket_no": ticket_no,
            "csrf": csrf,
            "year": self.config.year,
        }
        kwargs: Dict[str, Any] = {"data": payload}
        if timeout is not None:
            kwargs["timeout"] = httpx.Timeout(timeout)
        resp = await self._client.post(self.config.endpoints.reserve_do, **kwargs)
        # 不 raise_for_status,把 4xx/5xx 也交给上层根据 code 处理
        return {
            "status_code": resp.status_code,
            "text": resp.text,
            "json": _safe_json(resp),
        }


def _safe_json(resp: httpx.Response) -> Optional[Dict[str, Any]]:
    try:
        return resp.json()
    except Exception:
        return None
