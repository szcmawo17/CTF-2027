from enum import Enum
from typing import Protocol

MAX_CONCURRENCY = 8
LOCAL_CONCURRENCY = 4


class CheckerStatus(str, Enum):
    OK = "OK"
    DOWN = "DOWN"
    MUMBLE = "MUMBLE"
    ERROR = "ERROR"


class Checker(Protocol):
    def put_flag(self, team_service_id: int, flag_id: int, value: str) -> CheckerStatus: ...
    def get_flag(self, team_service_id: int, flag_id: int, expected_digest: str) -> CheckerStatus: ...
    def check_service(self, team_service_id: int) -> CheckerStatus: ...


class ProtocolFailure(Exception):
    def __init__(self, status, code, retryable=False):
        self.status, self.code, self.retryable = status, code, retryable
