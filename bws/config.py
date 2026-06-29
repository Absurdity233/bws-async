from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List


@dataclass(frozen=True)
class Endpoints:
    reserve_info: str
    reserve_do: str
    nav: str
    qr_generate: str
    qr_poll: str

    @classmethod
    def from_dict(cls, data: Dict[str, str]) -> "Endpoints":
        return cls(
            reserve_info=data["reserve_info"],
            reserve_do=data["reserve_do"],
            nav=data["nav"],
            qr_generate=data["qr_generate"],
            qr_poll=data["qr_poll"],
        )


@dataclass(frozen=True)
class Config:
    year: str
    act_days: List[str]
    reserve_types: List[int]
    endpoints: Endpoints
    referer: str
    ntp_hosts: List[str]
    ntp_timeout: float
    pre_sync_seconds: int
    request_timeout: float
    per_request_timeout: float
    warmup_seconds: int
    warmup_pings: int
    concurrency_per_task: int
    retry_interval: float
    too_early_interval: float
    risk_backoff_initial: float
    risk_backoff_max: float

    @classmethod
    def load(cls, path: Path) -> "Config":
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return cls(
            year=str(data["year"]),
            act_days=[str(d) for d in data["act_days"]],
            reserve_types=[int(t) for t in data["reserve_types"]],
            endpoints=Endpoints.from_dict(data["endpoints"]),
            referer=str(data["referer"]),
            ntp_hosts=[str(h) for h in data["ntp_hosts"]],
            ntp_timeout=float(data["ntp_timeout"]),
            pre_sync_seconds=int(data["pre_sync_seconds"]),
            request_timeout=float(data["request_timeout"]),
            per_request_timeout=float(data.get("per_request_timeout", 0.8)),
            warmup_seconds=int(data.get("warmup_seconds", 30)),
            warmup_pings=int(data.get("warmup_pings", 2)),
            concurrency_per_task=int(data["concurrency_per_task"]),
            retry_interval=float(data["retry_interval"]),
            too_early_interval=float(data["too_early_interval"]),
            risk_backoff_initial=float(data["risk_backoff_initial"]),
            risk_backoff_max=float(data["risk_backoff_max"]),
        )

    def with_overrides(self, **kwargs) -> "Config":
        return Config(**{**self.__dict__, **{k: v for k, v in kwargs.items() if v is not None}})
