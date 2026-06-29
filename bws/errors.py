"""B 站业务错误码与本地伪状态码。"""
from __future__ import annotations

from enum import Enum

SUCCESS = 0
TOO_EARLY = -702
SOLD_OUT = 75574

NOT_LOGIN = -101
CSRF_INVALID = -111
PARAM_ERROR = -400
RISK_CONTROL = -412
RATE_LIMIT = -509

NETWORK_RETRY = -100200
HTTP_RETRY = -100201
JSON_RETRY = -100202


class Outcome(Enum):
    """单次请求的处置策略。"""
    SUCCESS = "success"
    SOLD_OUT = "sold_out"
    TOO_EARLY = "too_early"
    RETRY_FAST = "retry_fast"
    RETRY_SLOW = "retry_slow"
    TERMINAL = "terminal"
    TERMINAL_GLOBAL = "terminal_global"  # -101 等需要停掉所有 task
    UNKNOWN = "unknown"


def classify(code: int) -> Outcome:
    if code == SUCCESS:
        return Outcome.SUCCESS
    if code == SOLD_OUT:
        return Outcome.SOLD_OUT
    if code == TOO_EARLY:
        return Outcome.TOO_EARLY
    if code in (NOT_LOGIN, CSRF_INVALID):
        return Outcome.TERMINAL_GLOBAL
    if code == PARAM_ERROR:
        return Outcome.TERMINAL
    if code in (RISK_CONTROL, RATE_LIMIT):
        return Outcome.RETRY_SLOW
    if code in (NETWORK_RETRY, HTTP_RETRY, JSON_RETRY):
        return Outcome.RETRY_FAST
    return Outcome.UNKNOWN


class BWSError(Exception):
    """业务异常基类。"""


class LoginError(BWSError):
    pass


class APIError(BWSError):
    def __init__(self, code: int, message: str, payload: dict | None = None):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.payload = payload or {}
