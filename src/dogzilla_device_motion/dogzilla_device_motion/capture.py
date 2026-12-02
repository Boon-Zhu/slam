"""Hand raw observations off the single UART worker to the ROS executor."""

from __future__ import annotations

import json
from queue import Empty, SimpleQueue
from time import monotonic_ns, time_ns
from uuid import UUID

from dogzilla_device_capture.contracts import Event, Feedback, SerialChunk
from dogzilla_device_capture.ros_messages import event_message, feedback_message
from rclpy.callback_groups import (  # type: ignore[import-untyped]
    MutuallyExclusiveCallbackGroup,
)
from rclpy.node import Node  # type: ignore[import-untyped]

from dogzilla_capture_interfaces.msg import (  # type: ignore[import-untyped]
    CaptureEvent,
)
from dogzilla_capture_interfaces.msg import (
    Feedback as FeedbackMessage,
)
from dogzilla_interfaces.msg import (  # type: ignore[import-untyped]
    AxisWrite,
    MotionCommand,
    MotionSession,
)

from .settings import Settings


def session_id(session: MotionSession | None) -> str:
    return str(UUID(bytes=bytes(session.session_id.uuid))) if session else ""


class CaptureStream:
    def __init__(self, node: Node, settings: Settings) -> None:
        self.settings = settings
        self.events = node.create_publisher(
            CaptureEvent, "/capture/device/events", 1024
        )
        self.feedback = node.create_publisher(
            FeedbackMessage, "/capture/device/feedback", 1024
        )
        self.records: SimpleQueue[tuple[str, Event | Feedback]] = SimpleQueue()
        self.guard = node.create_guard_condition(
            self.drain, callback_group=MutuallyExclusiveCallbackGroup()
        )

    def record(self, session: MotionSession | None, value: Event | Feedback) -> None:
        self.records.put((session_id(session), value))
        self.guard.trigger()

    def configuration(
        self, session: MotionSession | None, has_writer: bool, error: str = ""
    ) -> bool:
        settings = self.settings
        missing = [
            name
            for name, enabled in (
                ("feedback_methods", settings.queries),
                ("feedback_period_ms", settings.feedback_period_ms),
                ("feedback_budget_ms", settings.feedback_budget_ms),
                ("device_owner", has_writer),
            )
            if not enabled
        ]
        detail = json.dumps(
            {
                "backend": settings.backend,
                "methods": settings.queries,
                "period_ms": settings.feedback_period_ms,
                "budget_ms": settings.feedback_budget_ms,
                "missing": missing,
                "error": error,
            }
        )
        self.record(
            session,
            Event(
                "FEEDBACK_DISABLED" if missing or error else "FEEDBACK_ENABLED",
                "",
                time_ns(),
                monotonic_ns(),
                detail,
            ),
        )
        return not (missing or error)

    def axis_write(
        self, cmd: MotionCommand, axis: AxisWrite, chunks: tuple[SerialChunk, ...]
    ) -> None:
        detail = json.dumps(
            {
                "axis": axis.axis,
                "outcome": axis.outcome,
                "expected_bytes": axis.expected_bytes,
                "written_bytes": axis.written_bytes,
                "backend": self.settings.backend,
            }
        )
        self.record(
            cmd.session,
            Event(
                "AXIS_WRITE",
                str(UUID(bytes=bytes(cmd.command_id.uuid))),
                time_ns(),
                monotonic_ns(),
                detail,
                chunks,
            ),
        )

    def drain(self) -> None:
        while True:
            try:
                session, record = self.records.get_nowait()
            except Empty:
                return
            if isinstance(record, Event):
                self.events.publish(event_message(session, record))
            else:
                self.feedback.publish(feedback_message(session, record))
