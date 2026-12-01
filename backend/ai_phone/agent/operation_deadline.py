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


def received_deadline(message: dict) -> OperationDeadline | None:
    deadline = message.get("deadline")
    if isinstance(deadline, OperationDeadline):
        return deadline  # Already stamped in the receive lane, before work was queued.
    budget = _finite_number(message.get("timeout_sec"))
    if budget is not None and budget > 0:
        # The longest unified operation is a 20-second mobile observation.
        return OperationDeadline.after(max(0.001, min(20.0, budget)))
    wall_deadline = _finite_number(deadline)
    return OperationDeadline.local(wall_deadline) if wall_deadline is not None else None
