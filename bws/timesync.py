"""NTP 校时:多 host fallback、异步预校时、busy-wait 抢占。"""
from __future__ import annotations

import asyncio
import socket
import struct
import time
from typing import Iterable, List, Optional, Tuple

NTP_PORT = 123
NTP_DELTA = 2_208_988_800  # 1900-01-01 → 1970-01-01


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


class TimeSync:
    """维护本地时间与真实时间的偏移。多 host 任一成功即采用。"""

    def __init__(self, hosts: List[str], timeout: float) -> None:
        self.hosts = hosts
        self.timeout = timeout
        self._offset = 0.0
        self._last_host: Optional[str] = None
        self._lock = asyncio.Lock()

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


async def wait_until(target_ts: float, time_sync: TimeSync, *, busy_wait_threshold: float = 0.01) -> None:
    """等到 time_sync.now() >= target_ts。最后 busy_wait_threshold 秒切换到忙等以抢占。"""
    while True:
        remaining = target_ts - time_sync.now()
        if remaining <= busy_wait_threshold:
            break
        sleep_time = min(0.2, max(0.01, remaining / 20))
        await asyncio.sleep(sleep_time)
    # busy-wait 段
    while time_sync.now() < target_ts:
        pass
