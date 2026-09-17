"""抢票核心。

每个 ReserveTask 由一个 supervisor 维护 N 个 in-flight POST 请求,
任一成功即取消其余;风控 -412/-509 指数退避(per task);
-101 触发全局停止 Event。
"""
from __future__ import annotations

import asyncio
import time as _time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

import httpx
from rich.console import Console

from .api import ReserveClient
from .config import Config
from .errors import (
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
class ReserveTask:
    reserve_id: int
    title: str
    ticket_no: str
    date: str
    start_time: int
    raw: Dict[str, Any] = field(default_factory=dict, hash=False, compare=False)


@dataclass
class TaskResult:
    task: ReserveTask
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


async def fetch_full_reserve_info(api: ReserveClient, csrf: str) -> Dict[str, Any]:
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

@dataclass
class AttemptResult:
    """单次 POST 的处置结果(供 supervisor 调度用)。"""
    outcome: Outcome
    code: int
    message: str
    data: Optional[Dict[str, Any]]


class ReserveRunner:
    """编排所有 ReserveTask 的并发抢票。"""

    def __init__(
        self,
        api: ReserveClient,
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

    async def run(self, tasks: Sequence[ReserveTask]) -> List[TaskResult]:
        # 集中预热:T-warmup_seconds 起做一次,所有 task 共享同一份连接池
        warmup_task = None
        if self.config.warmup_seconds > 0 and self.config.warmup_pings > 0 and tasks:
            earliest = min(t.start_time for t in tasks)
            warmup_task = asyncio.create_task(
                self._warmup_at(earliest - self.config.warmup_seconds),
                name="warmup",
            )

        runners = [self._run_task(t) for t in tasks]
        results = await asyncio.gather(*runners, return_exceptions=False)
        if warmup_task is not None:
            warmup_task.cancel()
            try:
                await warmup_task
            except (asyncio.CancelledError, Exception):
                pass
        return results

    async def _warmup_at(self, target_ts: float) -> None:
        """T-warmup 时刻发 N 次 nav 请求,把 DNS/TLS/HTTP2 连接建好。"""
        # 等到 warmup 时刻(不需要 busy-wait 精度)
        while True:
            remaining = target_ts - self.time_sync.now()
            if remaining <= 0:
                break
            await asyncio.sleep(min(max(remaining, 0.05), 5.0))

        pings = self.config.warmup_pings
        t0 = _time.perf_counter()
        try:
            results = await asyncio.gather(
                *(self.api.get_nav() for _ in range(pings)),
                return_exceptions=True,
            )
            ok = sum(1 for r in results if not isinstance(r, Exception))
            elapsed = (_time.perf_counter() - t0) * 1000
            self.console.print(
                f"[green][预热][/green] {ok}/{pings} 次 nav 成功,耗时 {elapsed:.0f}ms,连接池就绪"
            )
        except Exception as exc:
            self.console.print(f"[yellow][预热] 失败: {exc}[/yellow]")

    async def _run_task(self, task: ReserveTask) -> TaskResult:
        self.console.print(
            f"[cyan]任务启动[/cyan] ID:{task.reserve_id} 日期:{task.date} "
            f"开始:{local_time_str(task.start_time)} 标题:{task.title}"
        )

        await self._wait_with_logs(task)
        if self.stop_event.is_set():
            return TaskResult(task, False, None, -1, "全局停止")

        return await self._race(task)

    async def _sleep_or_stop(self, seconds: float) -> bool:
        """等待指定时长或全局停止；返回是否因停止而提前结束。"""
        if self.stop_event.is_set():
            return True
        if seconds <= 0:
            return False
        try:
            await asyncio.wait_for(self.stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            return False
        return True

    async def _wait_until_or_stop(self, target_ts: float) -> bool:
        """等待目标时刻或全局停止；返回是否成功等到目标时刻。"""
        if self.stop_event.is_set():
            return False
        target_waiter = asyncio.create_task(
            wait_until(target_ts, self.time_sync),
            name="start-time-waiter",
        )
        stop_waiter = asyncio.create_task(self.stop_event.wait(), name="start-stop-waiter")
        try:
            done, pending = await asyncio.wait(
                {target_waiter, stop_waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for waiter in pending:
                waiter.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if target_waiter in done:
                await target_waiter
                return not self.stop_event.is_set()
            return False
        finally:
            for waiter in (target_waiter, stop_waiter):
                if not waiter.done():
                    waiter.cancel()
            await asyncio.gather(target_waiter, stop_waiter, return_exceptions=True)

    async def _wait_with_logs(self, task: ReserveTask) -> None:
        """等待开抢,定期打印剩余时间。最后 1 秒交给 wait_until 的 busy-wait。"""
        next_print = 0.0
        while not self.stop_event.is_set():
            remaining = task.start_time - self.time_sync.now()
            if remaining <= 1.0:
                break
            if _time.monotonic() >= next_print:
                self.console.print(
                    f"[提示] ID:{task.reserve_id} 距离开抢 {remaining:.1f}s "
                    f"NTP偏移={self.time_sync.offset:+.3f}s "
                    f"busy_wait阈值={self.time_sync.calibrator.threshold()*1000:.1f}ms"
                )
                next_print = _time.monotonic() + 30
            if await self._sleep_or_stop(min(0.5, max(0.05, remaining / 20))):
                return
        if self.stop_event.is_set():
            return
        await self._wait_until_or_stop(float(task.start_time))

    async def _attempt_once(self, task: ReserveTask) -> AttemptResult:
        """发一次 POST,转成 AttemptResult。"""
        try:
            resp = await self.api.post_reserve(
                task.reserve_id,
                task.ticket_no,
                self.csrf,
                timeout=self.config.per_request_timeout,
            )
        except httpx.TimeoutException:
            return AttemptResult(
                classify(NETWORK_RETRY),
                NETWORK_RETRY,
                f"超时 (>{self.config.per_request_timeout}s)",
                None,
            )
        except httpx.HTTPError as exc:
            return AttemptResult(
                classify(NETWORK_RETRY),
                NETWORK_RETRY,
                f"网络异常: {exc}",
                None,
            )
        return self._classify_response(resp)

    async def _race(self, task: ReserveTask) -> TaskResult:
        """T-0 后用单 supervisor 维护 N 个 in-flight POST,任一成功即结束。"""
        n = max(1, self.config.concurrency_per_task)
        winner: Optional[AttemptResult] = None
        risk_backoff = self.config.risk_backoff_initial
        in_flight: set[asyncio.Task[AttemptResult]] = set()
        stop_waiter = asyncio.create_task(self.stop_event.wait(), name="stop-waiter")

        def fill() -> None:
            while len(in_flight) < n and not self.stop_event.is_set():
                t = asyncio.create_task(
                    self._attempt_once(task),
                    name=f"reserve-{task.reserve_id}-attempt",
                )
                in_flight.add(t)

        async def drain() -> None:
            for t in in_flight:
                t.cancel()
            if in_flight:
                await asyncio.gather(*in_flight, return_exceptions=True)
            in_flight.clear()

        try:
            while winner is None and not self.stop_event.is_set():
                fill()
                if not in_flight:
                    break

                done, _pending = await asyncio.wait(
                    in_flight | {stop_waiter},
                    return_when=asyncio.FIRST_COMPLETED,
                )

                # 先收集本轮全部响应，再按业务优先级统一处理。
                completed_results: List[AttemptResult] = []
                for finished in done:
                    if finished is stop_waiter:
                        continue
                    in_flight.discard(finished)
                    try:
                        result = finished.result()
                    except asyncio.CancelledError:
                        continue
                    except Exception as exc:
                        self.console.print(f"[yellow][{task.reserve_id}] 请求异常: {exc}[/yellow]")
                        continue
                    completed_results.append(result)

                success = next(
                    (result for result in completed_results if result.outcome is Outcome.SUCCESS),
                    None,
                )
                if success is not None:
                    winner = success
                    break

                terminal_global = next(
                    (result for result in completed_results if result.outcome is Outcome.TERMINAL_GLOBAL),
                    None,
                )
                if terminal_global is not None:
                    self.console.print(
                        f"[red]全局错误 {terminal_global.code}: "
                        f"{terminal_global.message},停止所有任务[/red]"
                    )
                    self.stop_event.set()
                    winner = terminal_global
                    break

                sold_out = next(
                    (result for result in completed_results if result.outcome is Outcome.SOLD_OUT),
                    None,
                )
                if sold_out is not None:
                    self.console.print(
                        f"[yellow]已约满/达上限[/yellow] ID:{task.reserve_id} -> {sold_out.message}"
                    )
                    winner = sold_out
                    break

                terminal = next(
                    (result for result in completed_results if result.outcome is Outcome.TERMINAL),
                    None,
                )
                if terminal is not None:
                    self.console.print(f"[red]不可重试 {terminal.code}: {terminal.message}[/red]")
                    winner = terminal
                    break

                if stop_waiter in done:
                    break

                slow_retry = next(
                    (result for result in completed_results if result.outcome is Outcome.RETRY_SLOW),
                    None,
                )
                if slow_retry is not None:
                    self.console.print(
                        f"[yellow]风控/限频 {slow_retry.code},退避 {risk_backoff:.1f}s[/yellow] "
                        f"ID:{task.reserve_id}"
                    )
                    await drain()
                    if await self._sleep_or_stop(risk_backoff):
                        break
                    risk_backoff = min(risk_backoff * 2, self.config.risk_backoff_max)
                    continue

                retry_delays: List[float] = []
                if any(result.outcome is Outcome.TOO_EARLY for result in completed_results):
                    retry_delays.append(self.config.too_early_interval)
                if any(result.outcome is Outcome.RETRY_FAST for result in completed_results):
                    retry_delays.append(self.config.retry_interval)

                for result in completed_results:
                    if result.outcome is Outcome.UNKNOWN:
                        self.console.print(
                            f"[yellow]未识别业务码 {result.code}: {result.message}[/yellow]"
                        )

                if retry_delays:
                    await drain()
                    if await self._sleep_or_stop(max(retry_delays)):
                        break
        finally:
            await drain()
            stop_waiter.cancel()
            try:
                await stop_waiter
            except (asyncio.CancelledError, Exception):
                pass

        if winner is not None and winner.outcome is Outcome.SUCCESS:
            reserve_no = str((winner.data or {}).get("reserve_no", "未知"))
            uname = self.nav_user.get("uname") or "未知"
            uid = self.nav_user.get("mid") or "?"
            self.console.print(
                f"[bold green]{uname}-{uid} 预约成功 编号:{reserve_no} ID:{task.reserve_id}[/bold green]"
            )
            return TaskResult(task, True, reserve_no, 0, "成功")

        if winner is None:
            return TaskResult(task, False, None, -1, "已结束")
        return TaskResult(task, False, None, winner.code, winner.message)

    def _classify_response(self, resp: Dict[str, Any]) -> AttemptResult:
        status = int(resp.get("status_code") or 0)
        data = resp.get("json")
        if status != 200 or data is None:
            text = (resp.get("text") or "")[:200]
            code = HTTP_RETRY if status != 200 else JSON_RETRY
            return AttemptResult(classify(code), code, f"HTTP {status}: {text}", None)
        try:
            code = int(data.get("code", 999999))
        except Exception:
            code = 999999
        msg = str(data.get("message") or "")
        return AttemptResult(classify(code), code, msg, data.get("data"))
