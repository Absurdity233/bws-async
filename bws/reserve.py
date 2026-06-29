"""抢票核心。

每个 SelectedTask 派出 N 个协程在 T-0 同时并发 POST,任一成功即取消其余;
风控 -412/-509 指数退避(per task);-101 触发全局停止 Event。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

import httpx
from rich.console import Console

from .api import BiliAPI
from .config import Config
from .errors import (
    APIError,
    HTTP_RETRY,
    JSON_RETRY,
    NETWORK_RETRY,
    Outcome,
    classify,
)
from .timesync import TimeSync, wait_until
from .utils import local_time_str


@dataclass(frozen=True)
class DateOption:
    date: str
    screen_name: str
    ticket_no: str
    sku_name: str
    is_vip: bool
    activity_total: int
    activity_cur: int
    goods_total: int
    goods_cur: int
    item_count: int


@dataclass(frozen=True)
class SelectedTask:
    reserve_id: int
    title: str
    ticket_no: str
    date: str
    start_time: int
    raw: Dict[str, Any] = field(default_factory=dict, hash=False, compare=False)


@dataclass
class TaskResult:
    task: SelectedTask
    success: bool
    reserve_no: Optional[str]
    final_code: int
    final_message: str


# ---------- 信息聚合 ----------

_TOTAL_KEYS = ("total_count", "total_reserve_count", "reserve_total_count", "max_count")
_CUR_KEYS = ("cur_count", "cur_reserve_count", "reserve_count", "current_count")


def _max_int_for_keys(info: Any, keys: Sequence[str]) -> int:
    """对一层 dict 直接按已知 key 取 int,取最大;不再深度递归。"""
    if not isinstance(info, dict):
        return 0
    best = 0
    for key in keys:
        if key in info:
            try:
                best = max(best, int(info[key]))
            except Exception:
                pass
    return best


def _type_counts(daily_info: Any, reserve_type: int) -> tuple[int, int]:
    if not isinstance(daily_info, dict):
        return (0, 0)
    typed = (daily_info.get("type_counts") or {}).get(str(reserve_type)) or {}
    return _max_int_for_keys(typed, _TOTAL_KEYS), _max_int_for_keys(typed, _CUR_KEYS)


def aggregate_reserve_info(
    base: Dict[str, Any],
    typed: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    result: Dict[str, Any] = dict(base)
    days: set = set(base.keys())
    for daily in typed.values():
        if isinstance(daily, dict):
            days.update(daily.keys())

    for day in days:
        per_type: Dict[str, Dict[str, int]] = {}
        for rtype, daily in typed.items():
            if not isinstance(daily, dict) or day not in daily:
                continue
            info = daily.get(day)
            per_type[str(rtype)] = {
                "total_count": _max_int_for_keys(info, _TOTAL_KEYS),
                "cur_count": _max_int_for_keys(info, _CUR_KEYS),
            }
        if not per_type:
            continue
        base_daily = result.get(day)
        merged = dict(base_daily) if isinstance(base_daily, dict) else {}
        merged["total_count"] = sum(v["total_count"] for v in per_type.values())
        merged["cur_count"] = sum(v["cur_count"] for v in per_type.values())
        merged["type_counts"] = per_type
        result[day] = merged
    return result


async def fetch_full_reserve_info(api: BiliAPI, csrf: str) -> Dict[str, Any]:
    base = await api.get_reserve_info(csrf, -1)
    typed: Dict[str, Dict[str, Any]] = {}
    for rtype in api.config.reserve_types:
        data = await api.get_reserve_info(csrf, rtype)
        typed[str(rtype)] = data.get("user_reserve_info") or {}
    base["reserve_type_user_reserve_info"] = typed
    base["user_reserve_info"] = aggregate_reserve_info(
        base.get("user_reserve_info") or {},
        typed,
    )
    return base


def build_date_options(config: Config, data: Dict[str, Any]) -> List[DateOption]:
    user_reserve = data.get("user_reserve_info") or {}
    user_ticket = data.get("user_ticket_info") or {}
    reserve_list = data.get("reserve_list") or {}

    options: List[DateOption] = []
    for day in config.act_days:
        ri = user_reserve.get(day)
        ti = user_ticket.get(day)
        ticket_no = str((ti or {}).get("ticket") or "")
        if not ri or not ti or not ticket_no:
            continue
        atotal, acur = _type_counts(ri, 0)
        gtotal, gcur = _type_counts(ri, 1)
        options.append(DateOption(
            date=day,
            screen_name=str(ti.get("screen_name") or day),
            ticket_no=ticket_no,
            sku_name=str(ti.get("sku_name") or "未知票种"),
            is_vip=bool(ti.get("is_vip")),
            activity_total=atotal,
            activity_cur=acur,
            goods_total=gtotal,
            goods_cur=gcur,
            item_count=len(reserve_list.get(day) or []),
        ))
    return options


def effective_start_time(item: Dict[str, Any], is_vip_ticket: bool) -> int:
    """非 VIP 票遇到 VIP 优先场时,使用 next_reserve 的开始时间。"""
    reserve_begin = int(item.get("reserve_begin_time") or 0)
    vip_first = int(item.get("is_vip_ticket") or 0) == 1
    next_reserve = item.get("next_reserve") or {}
    next_begin = int(next_reserve.get("reserve_begin_time") or 0)
    if vip_first and not is_vip_ticket and next_begin:
        return next_begin
    return reserve_begin


# ---------- 抢票执行 ----------

class ReserveRunner:
    """编排所有 SelectedTask 的并发抢票。"""

    def __init__(
        self,
        api: BiliAPI,
        csrf: str,
        config: Config,
        time_sync: TimeSync,
        console: Console,
        nav_user: Dict[str, str],
    ) -> None:
        self.api = api
        self.csrf = csrf
        self.config = config
        self.time_sync = time_sync
        self.console = console
        self.nav_user = nav_user
        self.stop_event = asyncio.Event()  # 全局停止(-101 等触发)

    async def run(self, tasks: Sequence[SelectedTask]) -> List[TaskResult]:
        runners = [self._run_task(t) for t in tasks]
        return await asyncio.gather(*runners, return_exceptions=False)

    async def _run_task(self, task: SelectedTask) -> TaskResult:
        self.console.print(
            f"[cyan]任务启动[/cyan] ID:{task.reserve_id} 日期:{task.date} "
            f"开始:{local_time_str(task.start_time)} 标题:{task.title}"
        )

        # 等到开抢时刻
        await self._wait_with_logs(task)
        if self.stop_event.is_set():
            return TaskResult(task, False, None, -1, "全局停止")

        return await self._race(task)

    async def _wait_with_logs(self, task: SelectedTask) -> None:
        """等待开抢,定期打印剩余时间。最后 1 秒交给 wait_until 的 busy-wait。"""
        import time
        next_print = 0.0
        while not self.stop_event.is_set():
            now = self.time_sync.now()
            remaining = task.start_time - now
            if remaining <= 1.0:
                break
            if time.monotonic() >= next_print:
                self.console.print(
                    f"[提示] ID:{task.reserve_id} 距离开抢 {remaining:.1f}s "
                    f"NTP偏移={self.time_sync.offset:+.3f}s"
                )
                next_print = time.monotonic() + 30
            await asyncio.sleep(min(0.5, max(0.05, remaining / 20)))
        # 最后 1 秒精确等待
        await wait_until(float(task.start_time), self.time_sync)

    async def _race(self, task: SelectedTask) -> TaskResult:
        """T-0 时同 task 派 N 个协程并发提交,任一成功即结束。"""
        n = max(1, self.config.concurrency_per_task)
        success_event = asyncio.Event()
        winner: Dict[str, Any] = {}
        risk_backoff = self.config.risk_backoff_initial

        async def worker(worker_id: int) -> None:
            nonlocal risk_backoff
            while not success_event.is_set() and not self.stop_event.is_set():
                try:
                    resp = await self.api.post_reserve(task.reserve_id, task.ticket_no, self.csrf)
                except httpx.HTTPError as exc:
                    self.console.print(f"[yellow][{task.reserve_id}/w{worker_id}][/yellow] 网络异常: {exc}")
                    await asyncio.sleep(self.config.retry_interval)
                    continue

                outcome, code, msg, data = self._interpret(resp)

                if outcome is Outcome.SUCCESS:
                    if not success_event.is_set():
                        winner["data"] = data
                        winner["code"] = code
                        winner["message"] = msg
                        success_event.set()
                    return

                if outcome is Outcome.SOLD_OUT:
                    self.console.print(
                        f"[yellow]已约满/达上限[/yellow] ID:{task.reserve_id} -> {msg}"
                    )
                    winner.setdefault("code", code)
                    winner.setdefault("message", msg)
                    success_event.set()  # 用 success_event 当作"该 task 结束"信号
                    return

                if outcome is Outcome.TERMINAL_GLOBAL:
                    self.console.print(f"[red]全局错误 {code}: {msg},停止所有任务[/red]")
                    self.stop_event.set()
                    winner.setdefault("code", code)
                    winner.setdefault("message", msg)
                    return

                if outcome is Outcome.TERMINAL:
                    self.console.print(f"[red]不可重试 {code}: {msg}[/red]")
                    winner.setdefault("code", code)
                    winner.setdefault("message", msg)
                    success_event.set()
                    return

                if outcome is Outcome.TOO_EARLY:
                    await asyncio.sleep(self.config.too_early_interval)
                    continue

                if outcome is Outcome.RETRY_SLOW:
                    self.console.print(
                        f"[yellow]风控/限频 {code},退避 {risk_backoff:.1f}s[/yellow] ID:{task.reserve_id}"
                    )
                    await asyncio.sleep(risk_backoff)
                    risk_backoff = min(risk_backoff * 2, self.config.risk_backoff_max)
                    continue

                if outcome is Outcome.RETRY_FAST:
                    await asyncio.sleep(self.config.retry_interval)
                    continue

                # UNKNOWN
                self.console.print(f"[yellow]未识别业务码 {code}: {msg}[/yellow]")
                await asyncio.sleep(self.config.retry_interval)

        workers = [asyncio.create_task(worker(i), name=f"reserve-{task.reserve_id}-w{i}") for i in range(n)]
        # 等待 success_event 或 stop_event
        wait_stop = asyncio.create_task(self.stop_event.wait())
        wait_succ = asyncio.create_task(success_event.wait())
        await asyncio.wait({wait_stop, wait_succ}, return_when=asyncio.FIRST_COMPLETED)
        for w in workers:
            w.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        wait_stop.cancel()
        wait_succ.cancel()

        if "data" in winner and winner.get("code") == 0:
            reserve_no = str((winner["data"] or {}).get("reserve_no", "未知"))
            uname = self.nav_user.get("uname") or "未知"
            uid = self.nav_user.get("mid") or "?"
            self.console.print(
                f"[bold green]{uname}-{uid} 预约成功 编号:{reserve_no} ID:{task.reserve_id}[/bold green]"
            )
            return TaskResult(task, True, reserve_no, 0, "成功")
        return TaskResult(
            task,
            False,
            None,
            int(winner.get("code", -1)),
            str(winner.get("message", "已结束")),
        )

    def _interpret(self, resp: Dict[str, Any]) -> tuple[Outcome, int, str, Optional[Dict[str, Any]]]:
        status = int(resp.get("status_code") or 0)
        data = resp.get("json")
        if status != 200 or data is None:
            text = (resp.get("text") or "")[:200]
            code = HTTP_RETRY if status != 200 else JSON_RETRY
            return classify(code), code, f"HTTP {status}: {text}", None
        try:
            code = int(data.get("code", 999999))
        except Exception:
            code = 999999
        msg = str(data.get("message") or "")
        return classify(code), code, msg, data.get("data")
