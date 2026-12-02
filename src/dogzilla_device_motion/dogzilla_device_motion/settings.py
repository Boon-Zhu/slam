"""Startup-only parameters. Durations are representable in the v1 wire types."""

import math
from dataclasses import dataclass

from dogzilla_device_capture.vendor_adapter import QUERY_ADDRESSES


@dataclass(frozen=True)
class Settings:
    backend: str = "disabled"
    challenge_period_ms: int = 0
    challenge_window_ms: int = 0
    peer_timeout_ms: int = 0
    clock_margin_ms: int = 0
    max_segment_ms: int = 0
    ready_profiles: str = ""

    feedback_methods: str = ""
    feedback_period_ms: int = 0
    feedback_budget_ms: int = 0

    radar_max_age_ms: int = 0
    radar_period_ms: int = 0
    radar_max_invalid_arc_rad: float = 0.0
    radar_driver_pid: int = 0

    @property
    def queries(self) -> tuple[str, ...]:
        return tuple(
            name.strip() for name in self.feedback_methods.split(",") if name.strip()
        )

    def __post_init__(self) -> None:
        if self.backend not in {"disabled", "mock", "vendor"}:
            raise ValueError("backend must be disabled, mock or vendor")
        if (
            self.radar_driver_pid < 0
            or not 0 <= self.radar_max_invalid_arc_rad < math.tau
        ):
            raise ValueError("invalid radar configuration")
        if (
            len(set(self.queries)) != len(self.queries)
            or set(self.queries) - QUERY_ADDRESSES.keys()
        ):
            raise ValueError("duplicate or unsupported feedback query method")
        for value in (
            self.feedback_period_ms,
            self.feedback_budget_ms,
            self.radar_max_age_ms,
            self.radar_period_ms,
            self.challenge_period_ms,
            self.challenge_window_ms,
            self.peer_timeout_ms,
            self.clock_margin_ms,
            self.max_segment_ms,
        ):
            if not 0 <= value <= (2**63 - 1) // 1_000_000:
                raise ValueError("duration outside monotonic timer range")
