"""通用工具:cookie 解析、CSRF 提取、时间格式化。"""
from __future__ import annotations

import datetime as dt
from typing import Dict, List


USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.6 Safari/605.1.15"
)


def extract_csrf(cookie: str) -> str:
    for part in cookie.split(";"):
        key, sep, value = part.strip().partition("=")
        if sep and key == "bili_jct":
            return value.strip()
    return ""


def build_headers(cookie: str, referer: str) -> Dict[str, str]:
    return {
        "Pragma": "no-cache",
        "Accept": "application/json, text/plain, */*",
        "Sec-Fetch-Site": "same-site",
        "Accept-Language": "zh-CN,zh-Hans;q=0.9",
        "Cache-Control": "no-cache",
        "Sec-Fetch-Mode": "cors",
        "Origin": "https://www.bilibili.com",
        "Referer": referer,
        "Sec-Fetch-Dest": "empty",
        "Priority": "u=3, I",
        "Cookie": cookie,
        "User-Agent": USER_AGENT,
    }


def build_passport_headers() -> Dict[str, str]:
    return {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh-Hans;q=0.9",
        "Referer": "https://www.bilibili.com/",
        "User-Agent": USER_AGENT,
    }


def local_time_str(ts: float | int | None) -> str:
    if not ts:
        return "-"
    return dt.datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")


def cookie_items_to_text(items) -> str:
    """`[{"name": ..., "value": ...}, ...]` 形式的 cookie 项转字符串。"""
    if isinstance(items, str):
        return items.strip()
    if not isinstance(items, list):
        return ""
    parts: List[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        value = item.get("value")
        if name and value is not None:
            parts.append(f"{name}={value}")
    return "; ".join(parts)


def cookie_text_to_items(cookie: str) -> List[Dict[str, str]]:
    items: List[Dict[str, str]] = []
    for part in cookie.split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name:
            items.append({"name": name.strip(), "value": value.strip()})
    return items


def mask_ticket(ticket_no: str) -> str:
    if not ticket_no:
        return "-"
    return f"****{ticket_no[-4:]}"
