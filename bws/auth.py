"""登录与 cookie 处理。

支持三种方式:
- 扫码登录(异步轮询)
- 直接粘贴 cookie 文本
- 从当前目录的 cookie JSON 文件加载
"""
from __future__ import annotations

import asyncio
import glob
import io
import json
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, urlparse

import httpx
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt

from .config import Config
from .errors import LoginError
from .utils import (
    build_passport_headers,
    cookie_items_to_text,
    cookie_text_to_items,
    extract_csrf,
)

COOKIE_CACHE_PATH = Path("cookie.json")
COOKIE_PREFERRED_ORDER = ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid")


def save_cookie_cache(cookie: str, path: Path = COOKIE_CACHE_PATH) -> None:
    cache = {"_default": {"1": {"key": "cookie", "value": cookie_text_to_items(cookie)}}}
    with path.open("w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)


def load_cookie_from_json(path: Path) -> str:
    """从 JSON 文件提取 cookie。

    支持 `{"_default": {"<id>": {"key":"cookie","value":[{"name":..,"value":..},...]}}}` 这种格式。
    只看 `_default` 顶层路径,避免误命中其它 JSON 结构。
    """
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):
        default = data.get("_default")
        if isinstance(default, dict):
            for entry in default.values():
                if isinstance(entry, dict) and entry.get("key") == "cookie":
                    return cookie_items_to_text(entry.get("value"))
    return ""


def list_cookie_json_files() -> List[Path]:
    """扫描当前目录内可用作 cookie 源的 JSON 文件(排除缓存文件本身)。"""
    candidates: List[Path] = []
    for name in glob.glob("*.json"):
        path = Path(name)
        if path == COOKIE_CACHE_PATH:
            continue
        try:
            if load_cookie_from_json(path):
                candidates.append(path)
        except Exception:
            continue
    return sorted(candidates, key=lambda p: p.name)


def _collect_cookies_from_login(
    client_cookies: httpx.Cookies,
    response_headers: httpx.Headers,
    login_url: str = "",
) -> str:
    cookie_map: Dict[str, str] = {name: value for name, value in client_cookies.items()}

    raw_set_cookie = response_headers.get("Set-Cookie")
    if raw_set_cookie:
        simple = SimpleCookie()
        simple.load(raw_set_cookie)
        for name, morsel in simple.items():
            cookie_map[name] = morsel.value

    if login_url:
        for name, value in parse_qsl(urlparse(login_url).query, keep_blank_values=True):
            if name in {"SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid"}:
                cookie_map.setdefault(name, value)

    ordered = [n for n in COOKIE_PREFERRED_ORDER if n in cookie_map]
    ordered.extend(n for n in cookie_map if n not in ordered)
    return "; ".join(f"{n}={cookie_map[n]}" for n in ordered)


def _render_qr(console: Console, url: str) -> None:
    try:
        import qrcode
    except ImportError:
        console.print(Panel(
            f"未安装 qrcode 包,请打开链接扫码:\n[link={url}]{url}[/link]",
            title="扫码登录",
            border_style="yellow",
        ))
        return

    qr = qrcode.QRCode(border=1)
    qr.add_data(url)
    qr.make(fit=True)
    buf = io.StringIO()
    qr.print_ascii(out=buf, tty=False, invert=True)
    console.print(Panel(buf.getvalue(), title="请使用 bilibili App 扫码", border_style="cyan"))


async def login_by_qr(config: Config, console: Console) -> str:
    """扫码登录。"""
    messages = {86101: "等待扫码...", 86090: "已扫码,等待确认...", 86038: "二维码已过期"}

    async with httpx.AsyncClient(
        timeout=config.request_timeout,
        headers=build_passport_headers(),
    ) as client:
        resp = await client.get(config.endpoints.qr_generate)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise LoginError(f"二维码生成失败: {data}")
        payload = data.get("data") or {}
        login_url = str(payload.get("url") or "")
        qrcode_key = str(payload.get("qrcode_key") or "")
        if not login_url or not qrcode_key:
            raise LoginError(f"二维码响应缺少字段: {data}")

        _render_qr(console, login_url)
        console.print("[cyan]等待扫码,Ctrl+C 取消。[/cyan]")

        last_code: Optional[int] = None
        while True:
            await asyncio.sleep(2)
            poll_resp = await client.get(
                config.endpoints.qr_poll,
                params={"qrcode_key": qrcode_key},
            )
            poll_resp.raise_for_status()
            poll_data = poll_resp.json()
            inner = poll_data.get("data") or {}
            code = int(inner.get("code", poll_data.get("code", 999999)))

            if code != last_code:
                msg = messages.get(code) or inner.get("message") or poll_data.get("message") or code
                console.print(f"[cyan]{msg}[/cyan]")
                last_code = code

            if code == 0:
                cookie = _collect_cookies_from_login(
                    client.cookies,
                    poll_resp.headers,
                    str(inner.get("url") or ""),
                )
                if not cookie:
                    raise LoginError("扫码成功但未取到 Cookie")
                return cookie
            if code == 86038:
                raise LoginError("二维码已过期")


async def interactive_login(config: Config, console: Console, validator) -> str:
    """交互式登录流程。

    validator: async fn(cookie: str) -> bool, 验证 cookie 是否可用并打印用户信息。
    """
    from rich.table import Table

    # 优先用缓存
    if COOKIE_CACHE_PATH.exists():
        try:
            cached = load_cookie_from_json(COOKIE_CACHE_PATH)
        except Exception as exc:
            console.print(f"[yellow]读取 {COOKIE_CACHE_PATH} 失败: {exc}[/yellow]")
            cached = ""
        if cached:
            console.print(Panel.fit(f"检测到 {COOKIE_CACHE_PATH}", border_style="cyan"))
            if await validator(cached):
                if Confirm.ask("使用当前用户?", default=True):
                    return cached
                COOKIE_CACHE_PATH.unlink(missing_ok=True)
                console.print(f"[yellow]已删除 {COOKIE_CACHE_PATH}[/yellow]")
            else:
                COOKIE_CACHE_PATH.unlink(missing_ok=True)
                console.print(f"[yellow]{COOKIE_CACHE_PATH} 无效,已删除[/yellow]")

    choices = [
        ("扫码登录", "使用 bilibili App 扫码"),
        ("粘贴 Cookie", "形如 SESSDATA=xxx; bili_jct=xxx"),
        ("加载 JSON 文件", "读取当前目录的登录信息 JSON"),
    ]
    while True:
        table = Table(title="选择登录方式")
        table.add_column("序号", style="cyan", justify="right")
        table.add_column("方式")
        table.add_column("说明")
        for i, (name, desc) in enumerate(choices, 1):
            table.add_row(str(i), name, desc)
        console.print(table)

        choice = Prompt.ask("请选择", choices=["1", "2", "3"])
        try:
            if choice == "1":
                cookie = await login_by_qr(config, console)
            elif choice == "2":
                cookie = Prompt.ask("粘贴 Cookie (输入不回显)", password=True).strip()
            else:
                files = list_cookie_json_files()
                if not files:
                    raise LoginError("当前目录没有可用的 JSON cookie 文件")
                file_table = Table(title="选择 Cookie 文件")
                file_table.add_column("序号", style="cyan", justify="right")
                file_table.add_column("文件")
                for i, p in enumerate(files, 1):
                    file_table.add_row(str(i), str(p))
                console.print(file_table)
                idx = int(Prompt.ask("序号", choices=[str(i) for i in range(1, len(files) + 1)])) - 1
                cookie = load_cookie_from_json(files[idx])
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            console.print(f"[red]登录准备失败: {exc}[/red]")
            continue

        if not extract_csrf(cookie):
            console.print("[red]Cookie 中没有 bili_jct,无法用于 csrf,请重新登录[/red]")
            continue

        if await validator(cookie):
            save_cookie_cache(cookie)
            console.print(f"[green]已保存到 {COOKIE_CACHE_PATH}[/green]")
            return cookie
        console.print("[red]登录失败,请重新选择[/red]")
