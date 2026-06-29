"""BW乐园 自动预约脚本。

入口:
    python main.py                       # 使用 ./config.json
    python main.py --config other.json
    python main.py --concurrency 5       # 单 task 并发数覆盖
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import List

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm

from bws.api import BiliAPI
from bws.auth import interactive_login
from bws.config import Config
from bws.errors import BWSError
from bws.reserve import (
    ReserveRunner,
    SelectedTask,
    build_date_options,
    effective_start_time,
    fetch_full_reserve_info,
)
from bws.timesync import TimeSync
from bws.ui import (
    print_task_summary,
    print_user_info,
    select_category,
    select_date,
    select_items,
)
from bws.utils import extract_csrf


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="BW乐园自动预约脚本")
    p.add_argument("--config", default="config.json", help="配置文件路径(默认 ./config.json)")
    p.add_argument("--concurrency", type=int, default=None, help="单任务并发协程数")
    p.add_argument("--retry-interval", type=float, default=None, help="重试间隔(秒)")
    p.add_argument("--no-ntp", action="store_true", help="跳过 NTP 校时(调试用)")
    return p.parse_args()


async def amain() -> int:
    args = parse_args()
    console = Console()

    config_path = Path(args.config)
    if not config_path.exists():
        console.print(f"[red]配置文件不存在: {config_path}[/red]")
        return 2
    config = Config.load(config_path).with_overrides(
        concurrency_per_task=args.concurrency,
        retry_interval=args.retry_interval,
    )

    console.print(Panel.fit(
        "BW乐园自动预约脚本\n"
        "本项目免费开源,购买使用请向卖家退款",
        border_style="cyan",
    ))

    async def validator(cookie: str) -> bool:
        if not extract_csrf(cookie):
            console.print("[red]Cookie 缺少 bili_jct[/red]")
            return False
        try:
            async with BiliAPI(config, cookie) as api:
                user = await api.get_nav()
                print_user_info(console, user)
                return True
        except Exception as exc:
            console.print(f"[red]验证失败: {exc}[/red]")
            return False

    try:
        cookie = await interactive_login(config, console, validator)
    except KeyboardInterrupt:
        console.print("\n[yellow]用户中断[/yellow]")
        return 130

    csrf = extract_csrf(cookie)
    api = BiliAPI(config, cookie)
    try:
        nav_user = await api.get_nav()
    except Exception as exc:
        console.print(f"[yellow]nav 获取失败: {exc}[/yellow]")
        nav_user = {"mid": "?", "uname": "?"}

    # NTP 校时
    time_sync = TimeSync(config.ntp_hosts, config.ntp_timeout)
    if not args.no_ntp:
        ok, detail = await time_sync.sync()
        if ok:
            console.print(f"[green][校时][/green] {detail}")
        else:
            console.print("[yellow][校时] 所有 NTP host 均失败,使用本机时间[/yellow]")

    # 拉预约信息
    try:
        data = await fetch_full_reserve_info(api, csrf)
    except Exception as exc:
        console.print(f"[red]获取预约列表失败: {exc}[/red]")
        await api.aclose()
        return 1

    options = build_date_options(config, data)
    if not options:
        console.print(Panel.fit(
            "未发现可预约日期,可能是未购票或未绑定。",
            title="无可用日期",
            border_style="red",
        ))
        await api.aclose()
        return 1

    selected_date = select_date(console, options)
    all_items = list((data.get("reserve_list") or {}).get(selected_date.date) or [])
    if not all_items:
        console.print(f"[yellow]{selected_date.screen_name} 没有可选项目[/yellow]")
        await api.aclose()
        return 1
    category = select_category(console, all_items)
    filtered = all_items if category is None else [i for i in all_items if i.get("reserve_type") == category]
    chosen = select_items(console, filtered, selected_date.is_vip)
    if not chosen:
        await api.aclose()
        return 1

    tasks: List[SelectedTask] = [
        SelectedTask(
            reserve_id=int(item["reserve_id"]),
            title=str(item.get("act_title") or item["reserve_id"]),
            ticket_no=selected_date.ticket_no,
            date=selected_date.date,
            start_time=effective_start_time(item, selected_date.is_vip),
            raw=item,
        )
        for item in chosen
    ]

    print_task_summary(console, tasks)
    if not Confirm.ask("启动以上任务?", default=True):
        await api.aclose()
        return 0

    # 异步预校时
    if not args.no_ntp:
        def on_pre_sync_done(start_time: int, ok: bool, detail) -> None:
            tag = "[green][预校时][/green]" if ok else "[yellow][预校时][/yellow]"
            console.print(f"{tag} for {start_time}: {detail or '失败'}")
        await time_sync.schedule_pre_sync(
            (t.start_time for t in tasks),
            config.pre_sync_seconds,
            on_done=on_pre_sync_done,
        )

    runner = ReserveRunner(api, csrf, config, time_sync, console, nav_user)
    try:
        results = await runner.run(tasks)
    finally:
        await api.aclose()

    success = sum(1 for r in results if r.success)
    console.print(f"[bold]完成: {success}/{len(results)} 成功[/bold]")
    return 0 if success > 0 else 1


def main() -> int:
    try:
        return asyncio.run(amain())
    except KeyboardInterrupt:
        Console().print("\n[yellow]用户中断[/yellow]")
        return 130


if __name__ == "__main__":
    rc = main()
    if rc != 0 and os.name == "nt":
        try:
            input("按回车退出...")
        except Exception:
            pass
    sys.exit(rc)
