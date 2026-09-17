import asyncio
import time

import pytest

from bws.config import Config, Endpoints
from bws.errors import JSON_RETRY, NETWORK_RETRY, Outcome, RISK_CONTROL, TOO_EARLY
from bws.reserve import AttemptResult, ReserveRunner, ReserveTask
from bws.timesync import TimeSync


class NullConsole:
    def print(self, *args, **kwargs) -> None:
        pass


def make_config(**overrides) -> Config:
    values = {
        "year": "2026",
        "act_days": ["2026-09-17"],
        "reserve_types": [0, 1],
        "endpoints": Endpoints("", "", "", "", ""),
        "referer": "",
        "ntp_hosts": [],
        "ntp_timeout": 0.1,
        "pre_sync_seconds": 0,
        "request_timeout": 1.0,
        "per_request_timeout": 0.1,
        "warmup_seconds": 0,
        "warmup_pings": 0,
        "concurrency_per_task": 1,
        "retry_interval": 0.25,
        "too_early_interval": 0.5,
        "risk_backoff_initial": 1.0,
        "risk_backoff_max": 4.0,
    }
    values.update(overrides)
    return Config(**values)


def make_runner(**config_overrides) -> ReserveRunner:
    return ReserveRunner(
        api=None,
        csrf="csrf",
        config=make_config(**config_overrides),
        time_sync=TimeSync([], 0.1),
        console=NullConsole(),
        nav_user={"mid": "1", "uname": "tester"},
    )


def make_task() -> ReserveTask:
    return ReserveTask(1, "test", "ticket", "2026-09-17", 0)


def run_retry_case(first_result: AttemptResult, expected_delay: float) -> None:
    async def scenario() -> None:
        runner = make_runner()
        responses = [
            first_result,
            AttemptResult(Outcome.SUCCESS, 0, "ok", {"reserve_no": "R1"}),
        ]
        delays = []

        async def attempt_once(task: ReserveTask) -> AttemptResult:
            return responses.pop(0)

        async def sleep_or_stop(seconds: float) -> bool:
            delays.append(seconds)
            return False

        runner._attempt_once = attempt_once
        runner._sleep_or_stop = sleep_or_stop

        result = await runner._race(make_task())

        assert result.success is True
        assert delays == [expected_delay]

    asyncio.run(scenario())


def test_too_early_uses_too_early_interval() -> None:
    run_retry_case(
        AttemptResult(Outcome.TOO_EARLY, TOO_EARLY, "too early", None),
        0.5,
    )


@pytest.mark.parametrize("code", [NETWORK_RETRY, JSON_RETRY])
def test_fast_retry_errors_use_retry_interval(code: int) -> None:
    run_retry_case(
        AttemptResult(Outcome.RETRY_FAST, code, "retry", None),
        0.25,
    )


def test_risk_control_keeps_exponential_backoff() -> None:
    async def scenario() -> None:
        runner = make_runner(risk_backoff_initial=1.0, risk_backoff_max=4.0)
        responses = [
            AttemptResult(Outcome.RETRY_SLOW, RISK_CONTROL, "risk", None),
            AttemptResult(Outcome.RETRY_SLOW, RISK_CONTROL, "risk", None),
            AttemptResult(Outcome.SUCCESS, 0, "ok", {"reserve_no": "R1"}),
        ]
        delays = []

        async def attempt_once(task: ReserveTask) -> AttemptResult:
            return responses.pop(0)

        async def sleep_or_stop(seconds: float) -> bool:
            delays.append(seconds)
            return False

        runner._attempt_once = attempt_once
        runner._sleep_or_stop = sleep_or_stop

        result = await runner._race(make_task())

        assert result.success is True
        assert delays == [1.0, 2.0]

    asyncio.run(scenario())


def test_wait_until_returns_when_global_stop_is_set() -> None:
    async def scenario() -> None:
        runner = make_runner()
        waiter = asyncio.create_task(runner._wait_until_or_stop(time.time() + 1.0))
        await asyncio.sleep(0.01)
        runner.stop_event.set()

        reached_target = await asyncio.wait_for(waiter, timeout=0.2)

        assert reached_target is False

    asyncio.run(scenario())


def test_success_wins_over_simultaneous_risk_response(monkeypatch) -> None:
    async def scenario() -> None:
        runner = make_runner(concurrency_per_task=2)
        responses = [
            AttemptResult(Outcome.RETRY_SLOW, RISK_CONTROL, "risk", None),
            AttemptResult(Outcome.SUCCESS, 0, "ok", {"reserve_no": "R1"}),
        ]

        async def attempt_once(task: ReserveTask) -> AttemptResult:
            return responses.pop(0)

        real_wait = asyncio.wait

        async def wait_for_attempt_batch(awaitables, return_when):
            attempts = {
                awaitable
                for awaitable in awaitables
                if awaitable.get_name().startswith("reserve-")
            }
            await asyncio.gather(*attempts)
            return attempts, set(awaitables) - attempts

        runner._attempt_once = attempt_once
        monkeypatch.setattr(asyncio, "wait", wait_for_attempt_batch)
        try:
            result = await runner._race(make_task())
        finally:
            monkeypatch.setattr(asyncio, "wait", real_wait)

        assert result.success is True
        assert result.reserve_no == "R1"

    asyncio.run(scenario())
