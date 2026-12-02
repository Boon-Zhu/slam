"""Startup-only parameters. Durations are representable in the v1 wire types."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    backend: str = "disabled"
    challenge_period_ms: int = 0
    challenge_window_ms: int = 0
    peer_timeout_ms: int = 0
    clock_margin_ms: int = 0
    max_segment_ms: int = 0
    ready_profiles: str = ""

    def __post_init__(self) -> None:
        if self.backend not in {"disabled", "mock", "vendor"}:
            raise ValueError("backend must be disabled, mock or vendor")
        for value in (
            self.challenge_period_ms,
            self.challenge_window_ms,
            self.peer_timeout_ms,
            self.clock_margin_ms,
            self.max_segment_ms,
        ):
            if not 0 <= value <= (2**63 - 1) // 1_000_000:
                raise ValueError("duration outside monotonic timer range")
