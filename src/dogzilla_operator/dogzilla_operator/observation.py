from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock

from .link import new_id


@dataclass(frozen=True)
class Frame:
    identity: str
    generation: int
    jpeg: bytes
    earliest_ns: int
    decoded_ns: int
    expires_ns: int


class ObservationFeed:
    """Latest decoded frame, on the same monotonic clock as D.

    The installation supplies a verified worst-case capture-to-decode delay.
    It covers the encoder, transport, decoder and queues up to decoded().
    """

    def __init__(
        self, clock: Callable[[], int], capture_delay_ms: int, max_age_ms: int
    ):
        if not 0 < capture_delay_ms < max_age_ms:
            raise ValueError(
                "capture delay must be positive and below image maximum age"
            )
        self.clock = clock
        self.delay_ns = capture_delay_ms * 1_000_000
        self.age_ns = max_age_ms * 1_000_000
        self.lock = Lock()
        self.frame: Frame | None = None
        self.generation = 0
        self.on_loss: Callable[[], None] | None = None

    def decoded(self, jpeg: bytes) -> None:
        with self.lock:
            now = self.clock()
            if self.frame is not None and now >= self.frame.expires_ns:
                self.generation += 1
            earliest = now - self.delay_ns
            self.frame = Frame(
                new_id(), self.generation, jpeg, earliest, now, earliest + self.age_ns
            )

    def lost(self) -> None:
        with self.lock:
            self.generation += 1
            self.frame = None
        if self.on_loss is not None:
            self.on_loss()

    def current(self) -> Frame | None:
        with self.lock:
            if self.frame is not None and self.clock() < self.frame.expires_ns:
                return self.frame
            return None
