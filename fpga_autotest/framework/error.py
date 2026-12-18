from dataclasses import dataclass


@dataclass
class MachineHangedError(TimeoutError):
    machine_name: str


@dataclass
class MachineTimeoutError(TimeoutError):
    machine_name: str


@dataclass
class RasError(RuntimeError):
    ras_name: str = ""
    message: str = ""


class FtpTimeoutError(RuntimeError):
    pass


class CheckFailedError(AssertionError):
    """Raised when a recorded check fails and --fail-fast is active."""
