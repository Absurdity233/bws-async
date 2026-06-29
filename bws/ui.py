"""rich 交互层:日期/类型/项目选择与表格展示。"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Set

from rich import box
from rich.console import Console
from rich.prompt import IntPrompt, Prompt
from rich.table import Table

from .reserve import DateOption, SelectedTask, effective_start_time
from .utils import local_time_str, mask_ticket


def reserve_type_name(value: Any) -> str:
    try:
        v = int(value)
    except Exception:
        return "未知"
    return {0: "活动", 1: "商品"}.get(v, f"未知({v})")


def select_date(console: Console, options: Sequence[DateOption]) -> DateOption:
    table = Table(title="可预约日期", box=box.ROUNDED)
    table.add_column("序号", justify="right", style="cyan")
    table.add_column("日期")
    table.add_column("票种")
    table.add_column("票号")
    table.add_column("VIP")
    table.add_column("活动 已约/上限")
    table.add_column("商品 已约/上限")
    table.add_column("项目数", justify="right")

    for i, opt in enumerate(options, 1):
        table.add_row(
            str(i),
            opt.screen_name,
            opt.sku_name,
            mask_ticket(opt.ticket_no),
            "是" if opt.is_vip else "否",
            f"{opt.activity_cur}/{opt.activity_total}",
            f"{opt.goods_cur}/{opt.goods_total}",
            str(opt.item_count),
        )
    console.print(table)
    choice = IntPrompt.ask("选择日期", choices=[str(i) for i in range(1, len(options) + 1)])
    return options[choice - 1]


def select_category(console: Console, items: Sequence[Dict[str, Any]]) -> Optional[int]:
    counts = {0: 0, 1: 0}
    for item in items:
        try:
            t = int(item.get("reserve_type"))
        except Exception:
            continue
        if t in counts:
            counts[t] += 1
    rows = [
        ("全部", "活动+商品", str(len(items))),
        ("活动", "reserve_type=0", str(counts[0])),
        ("商品", "reserve_type=1", str(counts[1])),
    ]
    table = Table(title="预约类型", box=box.ROUNDED)
    table.add_column("序号", justify="right", style="cyan")
    table.add_column("类型")
    table.add_column("说明")
    table.add_column("数量", justify="right")
    for i, (a, b, c) in enumerate(rows, 1):
        table.add_row(str(i), a, b, c)
    console.print(table)
    choice = IntPrompt.ask("选择类型", choices=["1", "2", "3"])
    return {1: None, 2: 0, 3: 1}[choice]


def _parse_multi(raw: str, max_index: int) -> List[int]:
    result: Set[int] = set()
    for part in re.split(r"[,，\s]+", raw.strip().lower()):
        if not part:
            continue
        if part in ("all", "全部"):
            return list(range(1, max_index + 1))
        if "-" in part:
            left, right = part.split("-", 1)
            start, end = int(left), int(right)
            if start > end:
                start, end = end, start
            result.update(range(start, end + 1))
        else:
            result.add(int(part))
    invalid = [i for i in result if i < 1 or i > max_index]
    if invalid:
        raise ValueError(f"序号超出范围: {invalid}")
    return sorted(result)


def select_items(
    console: Console,
    items: Sequence[Dict[str, Any]],
    is_vip_ticket: bool,
) -> List[Dict[str, Any]]:
    sorted_items = sorted(
        items,
        key=lambda x: (
            effective_start_time(x, is_vip_ticket) or 2**31,
            int(x.get("display_index") or x.get("reserve_id") or 0),
        ),
    )
    if not sorted_items:
        return []

    table = Table(title="可选择预约项目", box=box.ROUNDED, show_lines=True)
    table.add_column("序号", justify="right", style="cyan")
    table.add_column("ID", justify="right")
    table.add_column("类型")
    table.add_column("标题", overflow="fold")
    table.add_column("预约开始")
    table.add_column("库存(普/VIP)", justify="right")
    table.add_column("地点", overflow="fold")

    for i, item in enumerate(sorted_items, 1):
        stock = f"{item.get('standard_stock', '-')}/{item.get('vip_stock', '-')}"
        table.add_row(
            str(i),
            str(item.get("reserve_id", "-")),
            reserve_type_name(item.get("reserve_type")),
            str(item.get("act_title") or "-"),
            local_time_str(effective_start_time(item, is_vip_ticket)),
            stock,
            str(item.get("reserve_location") or "-"),
        )
    console.print(table)

    while True:
        raw = Prompt.ask("选择项目序号(支持 1,3,5-7 或 all)")
        try:
            indexes = _parse_multi(raw, len(sorted_items))
        except Exception as exc:
            console.print(f"[red]格式错误: {exc}[/red]")
            continue
        if indexes:
            return [sorted_items[i - 1] for i in indexes]
        console.print("[yellow]至少选择一项[/yellow]")


def print_task_summary(console: Console, tasks: Sequence[SelectedTask]) -> None:
    table = Table(title="待启动任务", box=box.ROUNDED)
    table.add_column("ID", justify="right")
    table.add_column("日期")
    table.add_column("开始时间")
    table.add_column("票号")
    table.add_column("标题", overflow="fold")
    for t in tasks:
        table.add_row(
            str(t.reserve_id),
            t.date,
            local_time_str(t.start_time),
            mask_ticket(t.ticket_no),
            t.title,
        )
    console.print(table)


def print_user_info(console: Console, user: Dict[str, str]) -> None:
    table = Table(title="登录账号", box=box.SIMPLE_HEAVY)
    table.add_column("字段", style="cyan")
    table.add_column("值")
    table.add_row("UID", user.get("mid", "?"))
    table.add_row("昵称", user.get("uname", "?"))
    console.print(table)
