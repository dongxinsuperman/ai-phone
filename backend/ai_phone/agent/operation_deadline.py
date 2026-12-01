"""Local monotonic deadlines for unified device operations."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class OperationDeadline:
    at: float

    @classmethod
    def after(cls, seconds: float) -> OperationDeadline:
        return cls(time.monotonic() + seconds)

    @classmethod
    def local(cls, deadline: OperationDeadline | float) -> OperationDeadline:
        return deadline if isinstance(deadline, cls) else cls.after(deadline - time.time())

    def remaining(self) -> float:
        return self.at - time.monotonic()

    def cap(self, seconds: float) -> OperationDeadline:
        return OperationDeadline(min(self.at, time.monotonic() + seconds))

    def reserve(self, seconds: float) -> OperationDeadline:
        return OperationDeadline(self.at - seconds)


def seconds_left(deadline: OperationDeadline | float) -> float:
    # The native WDA/HDC paths also call their existing helpers with wall deadlines.
    return deadline.remaining() if isinstance(deadline, OperationDeadline) else deadline - time.time()


def _finite_number(value) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


@dataclass(frozen=True, slots=True)
class ServerClockSample:
    offset: float
    rtt: float
    sampled_at: float

    @classmethod
    def from_pong(cls, server_time, sent_at: float, received_at: float) -> ServerClockSample | None:
        wall_time = _finite_number(server_time)
        rtt = received_at - sent_at
        if wall_time is None or not 0 <= rtt <= 1.0:
            return None
        # The Server replied after the ping was sent, so this bounds its clock offset from above.
        return cls(wall_time - sent_at, rtt, received_at)


def received_deadline(message: dict, *, server_clock: ServerClockSample | None = None) -> OperationDeadline | None:
    deadline = message.get("deadline")
    if isinstance(deadline, OperationDeadline):
        return deadline  # Already stamped in the receive lane, before work was queued.
    budget = _finite_number(message.get("timeout_sec"))
    wall_deadline = _finite_number(deadline)
    if budget is not None and budget > 0:
        # The longest unified operation is a 20-second mobile observation.
        remaining = max(0.001, min(20.0, budget))
        now = time.monotonic()
        if server_clock is not None and wall_deadline is not None:
            peer_remaining = wall_deadline - (now + server_clock.offset)
            remaining = min(remaining, peer_remaining)
        return OperationDeadline(now + remaining)
    return OperationDeadline.local(wall_deadline) if wall_deadline is not None else None
