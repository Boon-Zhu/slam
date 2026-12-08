"""Inspect actual serial counts from the exclusive capture adapter."""

from collections.abc import Callable
from typing import Protocol

from dogzilla_device_capture.contracts import DeviceError, Feedback, SerialChunk
from dogzilla_device_capture.mock_device import MockDevice
from dogzilla_device_capture.vendor_adapter import VendorAdapter, open_vendor_device

from dogzilla_interfaces.msg import AxisWrite as Axis  # type: ignore[import-untyped]

# The pinned vendor sends one nine-byte register frame for each of these calls.
AXIS_REGISTERS = {
    Axis.X: ("x", 0x30),
    Axis.Y: ("y", 0x31),
    Axis.MARK_TIME: ("mark_time", 0x3C),
    Axis.TURN: ("turn", 0x32),
}


WriteResult = tuple[Axis, tuple[SerialChunk, ...]]


class Writer(Protocol):
    def write(self, axis: int, value: int) -> WriteResult: ...
    def query(self, method: str, interrupt: Callable[[], bool]) -> Feedback: ...
    def close(self) -> None: ...


class MockWriter:
    """Synthetic backend. No serial import or device open is needed."""

    def __init__(self) -> None:
        self.device = MockDevice()

    def query(self, method: str, interrupt: Callable[[], bool]) -> Feedback:
        return self.device.query(method, interrupt)

    def write(self, axis: int, value: int) -> WriteResult:
        return Axis(
            axis=axis, expected_bytes=9, written_bytes=9, outcome=Axis.COMPLETE
        ), ()

    def close(self) -> None:
        self.device.close()


class VendorWriter:
    def __init__(self, adapter: VendorAdapter) -> None:
        self.adapter = adapter

    def query(self, method: str, interrupt: Callable[[], bool]) -> Feedback:
        return self.adapter.query_nonblocking(method, interrupt)

    def write(self, axis: int, value: int) -> WriteResult:
        name, register = AXIS_REGISTERS[axis]
        failed = False
        try:
            chunks = self.adapter.write_axis(name, value)
        except DeviceError as exc:
            chunks = exc.chunks
            failed = True
        requests = [c.data for c in chunks if c.op == "write_request"]
        writes = [c.data for c in chunks if c.op == "write"]
        result = Axis(
            axis=axis, expected_bytes=9, written_bytes=-1, outcome=Axis.UNKNOWN
        )
        if len(requests) != 1 or len(requests[0]) != 9 or requests[0][4] != register:
            return result, chunks
        if len(writes) == 1 and requests[0].startswith(writes[0]):
            result.written_bytes = len(writes[0])
            if result.written_bytes < 9:
                result.outcome = Axis.SHORT_WRITE
            elif not failed:
                result.outcome = Axis.COMPLETE
            else:
                result.outcome = Axis.FAILED
        elif failed and any(c.op == "write_failed_unknown_count" for c in chunks):
            result.outcome = Axis.FAILED
        return result, chunks

    def close(self) -> None:
        self.adapter.close()


def open_writer(backend: str) -> Writer | None:
    if backend == "mock":
        return MockWriter()
    if backend == "vendor":
        return VendorWriter(open_vendor_device())
    return None
