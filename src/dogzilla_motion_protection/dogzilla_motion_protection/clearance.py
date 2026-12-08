"""Distances and angular coverage in the horizontal plane through the laser origin."""

import math
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class Scan:
    stamp_ns: int
    frame: str
    angle_min: float
    increment: float
    range_min: float
    range_max: float
    ranges: Sequence[float]
    yaw: float

    def minimum(self, direction: float | None, max_gap: float) -> tuple[float, bool]:
        """Minimum observed range and whether the whole requested region is known."""
        step = abs(self.increment)
        if not (
            math.isfinite(self.angle_min)
            and math.isfinite(self.yaw)
            and 0 < step <= max_gap
            and 0 < self.range_min < self.range_max < math.inf
            and -step * 0.01
            <= math.tau - (len(self.ranges) - 1) * step
            <= max_gap + 1e-6
        ):
            return math.inf, False
        minimum = math.inf
        complete = True
        for i, distance in enumerate(self.ranges):
            angle = self.yaw + self.angle_min + i * self.increment
            if direction is not None and math.cos(angle - direction) < -math.sin(
                step / 2
            ):
                continue
            if (
                not math.isfinite(distance)
                or not self.range_min <= distance <= self.range_max
            ):
                complete = False
            else:
                minimum = min(minimum, distance)
        return minimum, complete and math.isfinite(minimum)
