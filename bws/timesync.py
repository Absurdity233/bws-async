"""NTP 校时:多 host fallback、异步预校时、自适应 busy-wait 抢占。"""
from __future__ import annotations

import asyncio
import socket
import struct
import time
from collections import deque
from typing import Deque, Iterable, List, Optional, Tuple

NTP_PORT = 123
NTP_DELTA = 2_208_988_800  # 1900-01-01 → 1970-01-01

# busy-wait 阈值的安全区间。Windows 上 asyncio.sleep 的实际唤醒延迟通常 1-15ms。
BUSY_WAIT_MIN = 0.001   # 不能小于这个,否则 busy-wait 完全没意义
BUSY_WAIT_MAX = 0.030   # 也不能太大,白白烧 CPU
BUSY_WAIT_DEFAULT = 0.010


def _query_ntp_sync(host: str, timeout: float) -> Tuple[float, float]:
    packet = b"\x1b" + 47 * b"\0"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        t0 = time.time()
        sock.sendto(packet, (host, NTP_PORT))
        data, _ = sock.recvfrom(48)
        t3 = time.time()
    if len(data) < 48:
        raise RuntimeError(f"NTP 响应长度异常: {len(data)}")
    unpacked = struct.unpack("!12I", data[:48])
    recv_ts = unpacked[8] + unpacked[9] / 2**32 - NTP_DELTA
    tx_ts = unpacked[10] + unpacked[11] / 2**32 - NTP_DELTA
    offset = ((recv_ts - t0) + (tx_ts - t3)) / 2
    rtt = max((t3 - t0) - (tx_ts - recv_ts), 0.0)
    return offset, rtt


class SleepCalibrator:
    """测量 asyncio.sleep 的实际唤醒延迟,给出 busy-wait 阈值建议。

    每次调用 measure(requested, actual) 记一个样本;threshold() 返回基于
    最近 N 次样本 p95 的 busy-wait 阈值,clip 到 [BUSY_WAIT_MIN, BUSY_WAIT_MAX]。
    """

    def __init__(self, window: int = 16) -> None:
        self._overshoots: Deque[float] = deque(maxlen=window)

    def measure(self, requested: float, actual: float) -> None:
        overshoot = max(0.0, actual - requested)
        self._overshoots.append(overshoot)

    @property
    def samples(self) -> int:
        return len(self._overshoots)

    def threshold(self) -> float:
        if not self._overshoots:
            return BUSY_WAIT_DEFAULT
        sorted_vals = sorted(self._overshoots)
        # p95
        idx = max(0, int(len(sorted_vals) * 0.95) - 1)
        p95 = sorted_vals[idx]
        # 留 1.5x safety margin,clip 到合理区间
        return max(BUSY_WAIT_MIN, min(BUSY_WAIT_MAX, p95 * 1.5))


class TimeSync:
    """维护本地时间与真实时间的偏移。多 host 任一成功即采用。"""

    def __init__(self, hosts: List[str], timeout: float) -> None:
        self.hosts = hosts
        self.timeout = timeout
        self._offset = 0.0
        self._last_host: Optional[str] = None
        self._lock = asyncio.Lock()
        self.calibrator = SleepCalibrator()

    @property
    def offset(self) -> float:
        return self._offset

    @property
    def last_host(self) -> Optional[str]:
        return self._last_host

    def now(self) -> float:
        return time.time() + self._offset

    async def sync(self) -> Tuple[bool, Optional[str]]:
        """轮询所有 host,任一成功即返回。"""
        loop = asyncio.get_event_loop()
        async with self._lock:
            for host in self.hosts:
                try:
                    offset, rtt = await loop.run_in_executor(
                        None, _query_ntp_sync, host, self.timeout
                    )
                except Exception:
                    continue
                self._offset = offset
                self._last_host = host
                return True, f"{host} offset={offset:+.3f}s rtt={rtt*1000:.1f}ms"
            return False, None

    async def schedule_pre_sync(
        self,
        start_times: Iterable[int],
        pre_sync_seconds: int,
        on_done=None,
    ) -> List[asyncio.Task]:
        """为每个唯一开抢时间起一个 T-pre_sync_seconds 的预校时任务。"""
        unique = sorted({int(t) for t in start_times if t})
        tasks: List[asyncio.Task] = []
        for start_time in unique:
            tasks.append(asyncio.create_task(
                self._pre_sync_worker(start_time, pre_sync_seconds, on_done),
                name=f"ntp-pre-sync-{start_time}",
            ))
        return tasks

    async def _pre_sync_worker(self, start_time: int, pre_sync_seconds: int, on_done) -> None:
        target = start_time - pre_sync_seconds
        while True:
            remaining = target - self.now()
            if remaining <= 0:
                break
            await asyncio.sleep(min(max(remaining, 0.05), 5.0))
        ok, detail = await self.sync()
        if on_done is not None:
            on_done(start_time, ok, detail)


async def calibrated_sleep(seconds: float, calibrator: SleepCalibrator) -> None:
    """asyncio.sleep 的薄封装,顺便测一下实际唤醒延迟喂给 calibrator。"""
    t0 = time.perf_counter()
    await asyncio.sleep(seconds)
    actual = time.perf_counter() - t0
    calibrator.measure(seconds, actual)


async def wait_until(
    target_ts: float,
    time_sync: TimeSync,
    *,
    busy_wait_threshold: Optional[float] = None,
) -> None:
    """等到 time_sync.now() >= target_ts。

    最后 busy_wait_threshold 秒切换到忙等以抢占。若 threshold=None,
    使用 time_sync.calibrator 给出的自适应值。
    """
    while True:
        remaining = target_ts - time_sync.now()
        threshold = busy_wait_threshold if busy_wait_threshold is not None else time_sync.calibrator.threshold()
        if remaining <= threshold:
            break
        sleep_time = min(0.2, max(0.01, remaining / 20))
        await calibrated_sleep(sleep_time, time_sync.calibrator)
    # busy-wait 段
    while time_sync.now() < target_ts:
        pass
