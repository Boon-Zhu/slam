"""ROS endpoints for the device owner. ROS callbacks never write the UART."""

from __future__ import annotations

import signal
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import asdict
from itertools import cycle
from threading import Condition, Event, Thread
from time import monotonic_ns

import rclpy  # type: ignore[import-untyped]
from rcl_interfaces.msg import ParameterDescriptor  # type: ignore[import-untyped]
from rclpy.callback_groups import (  # type: ignore[import-untyped]
    MutuallyExclusiveCallbackGroup,
)
from rclpy.executors import MultiThreadedExecutor  # type: ignore[import-untyped]
from rclpy.node import Node  # type: ignore[import-untyped]
from rclpy.parameter import Parameter  # type: ignore[import-untyped]
from rclpy.qos import (  # type: ignore[import-untyped]
    DurabilityPolicy,
    QoSProfile,
    ReliabilityPolicy,
)
from rclpy.signals import SignalHandlerOptions  # type: ignore[import-untyped]

from dogzilla_interfaces.msg import (  # type: ignore[import-untyped]
    MotionCapabilities,
    MotionChallenge,
    MotionCommand,
    MotionReceipt,
)
from dogzilla_interfaces.srv import BindMotionSession  # type: ignore[import-untyped]

from .backend import Writer, open_writer
from .capture import CaptureStream
from .execution import AXES, Execution
from .radar import RadarMonitor
from .settings import Settings

WorkItem = tuple[
    str,
    MotionCommand | BindMotionSession.Request,
    Future[BindMotionSession.Response] | None,
]


class MotionDevice(Node):  # type: ignore[misc]
    def __init__(
        self,
        *,
        writer_factory: Callable[[str], Writer | None] = open_writer,
        namespace: str | None = None,
        parameter_overrides: list[Parameter] | None = None,
    ) -> None:
        super().__init__(
            "motion_device",
            namespace=namespace,
            parameter_overrides=parameter_overrides,
        )
        descriptor = ParameterDescriptor(read_only=True)
        settings = Settings(
            **{
                k: self.declare_parameter(k, v, descriptor).value
                for k, v in asdict(Settings()).items()
            }
        )
        latest = QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT)
        state = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)
        capabilities = self.create_publisher(MotionCapabilities, "capabilities", state)
        challenge = self.create_publisher(MotionChallenge, "command_challenge", latest)
        receipt = self.create_publisher(MotionReceipt, "receipt", 32)
        self.capture = CaptureStream(self, settings)
        self.radar = RadarMonitor(self, settings, latest)

        def advertise(msg: MotionCapabilities) -> None:
            self.radar.epoch = msg.device_epoch
            capabilities.publish(msg)

        self._condition = Condition()
        self._priority: deque[WorkItem] = deque()
        self._movement: WorkItem | None = None
        self._closing = False
        self._thread = Thread(
            target=self._run,
            args=(
                writer_factory,
                settings,
                advertise,
                challenge.publish,
                receipt.publish,
            ),
        )
        self.create_subscription(
            MotionCommand,
            "stop",
            self._stop,
            10,
            callback_group=MutuallyExclusiveCallbackGroup(),
        )
        self.create_subscription(MotionCommand, "command", self._move, latest)
        self.create_service(
            BindMotionSession,
            "bind_device",
            self._bind,
            callback_group=MutuallyExclusiveCallbackGroup(),
        )
        self._thread.start()

    def _bind(
        self, req: BindMotionSession.Request, resp: BindMotionSession.Response
    ) -> BindMotionSession.Response:
        future: Future[BindMotionSession.Response] = Future()
        with self._condition:
            if self._closing or not self._thread.is_alive():
                return BindMotionSession.Response(
                    request_id=req.request_id, reason="CONTROL_LOST"
                )
            self._priority.append(("bind", req, future))
            self._condition.notify()
        return future.result()

    def _stop(self, msg: MotionCommand) -> None:
        with self._condition:
            self._priority.append(("stop", msg, None))
            self._condition.notify()

    def _move(self, msg: MotionCommand) -> None:
        with self._condition:
            self._movement = ("move", msg, None)
            self._condition.notify()

    def _run(
        self,
        writer_factory: Callable[[str], Writer | None],
        settings: Settings,
        advertise: Callable[[MotionCapabilities], None],
        challenge: Callable[[MotionChallenge], None],
        receipt: Callable[[MotionReceipt], None],
    ) -> None:
        try:
            writer = writer_factory(settings.backend)
        except Exception as exc:
            self.get_logger().error(f"Device unavailable: {exc}")
            writer = None
        engine = Execution(
            writer, settings, advertise, challenge, receipt, self.capture.axis_write
        )
        query_error = ""
        query_enabled = self.capture.configuration(None, writer is not None)
        methods = cycle(settings.queries)
        next_query = 0
        period = max(1, settings.challenge_period_ms or 1000) * 1_000_000
        next_heartbeat = 0
        try:
            while True:
                now = monotonic_ns()
                if engine.deadline and now >= engine.deadline:
                    engine.emergency("COMMAND_TIMEOUT")
                if now >= next_heartbeat:
                    engine.heartbeat()
                    next_heartbeat = now + period
                wake = min(next_heartbeat, engine.deadline or next_heartbeat)
                work = None
                with self._condition:
                    if self._closing:
                        break
                    if self._priority:
                        work = self._priority.popleft()
                    elif self._movement:
                        work = self._movement
                        self._movement = None
                    elif not query_enabled or now < next_query:
                        if query_enabled:
                            wake = min(wake, next_query)
                        self._condition.wait(max(0, wake - monotonic_ns()) / 1e9)
                        continue
                if work is None:
                    assert writer is not None
                    until = min(
                        wake, monotonic_ns() + settings.feedback_budget_ms * 1_000_000
                    )
                    method = next(methods)
                    try:
                        sample = writer.query(
                            method, lambda: self._query_interrupted(until)
                        )
                    except Exception as exc:
                        query_error = f"{type(exc).__name__}: {exc} ({method})"
                        query_enabled = self.capture.configuration(
                            engine.session, True, query_error
                        )
                    else:
                        self.capture.record(engine.session, sample)
                    next_query = (
                        monotonic_ns() + settings.feedback_period_ms * 1_000_000
                    )
                    continue
                kind, request, future = work
                if future is not None:
                    previous = engine.session
                    result = engine.bind(request)
                    if engine.session != previous:
                        self.capture.configuration(
                            engine.session, writer is not None, query_error
                        )
                    future.set_result(result)
                else:
                    engine.command(
                        request, kind == "stop", lambda: self._interrupted(engine)
                    )
        finally:
            with self._condition:
                self._closing = True
                for _, req, future in self._priority:
                    if future is not None and not future.done():
                        future.set_result(
                            BindMotionSession.Response(
                                request_id=req.request_id, reason="CONTROL_LOST"
                            )
                        )
            if engine.active:
                try:
                    engine.emergency("CONTROL_LOST")
                except Exception:
                    # A lost ROS context must not prevent shutdown zeros.
                    if writer:
                        for axis in AXES:
                            try:
                                writer.write(axis, 0)
                            except Exception as exc:
                                self.get_logger().error(f"Shutdown axis {axis}: {exc}")
            if writer:
                writer.close()

    def _query_interrupted(self, until: int) -> bool:
        with self._condition:
            return bool(
                self._closing
                or self._priority
                or self._movement
                or monotonic_ns() >= until
            )

    def _interrupted(self, engine: Execution) -> bool:
        with self._condition:
            return self._closing or any(
                kind == "stop"
                and request.session == engine.session
                and bytes(request.command_id.uuid) not in engine.results
                and not engine.is_retired_stop(request)
                for kind, request, _ in self._priority
            )

    def destroy_node(self) -> None:
        with self._condition:
            self._closing = True
            self._condition.notify_all()
        self._thread.join()
        if self.context.ok():
            self.capture.drain()
        self.radar.close()
        super().destroy_node()


def main(args: list[str] | None = None) -> None:
    rclpy.init(args=args, signal_handler_options=SignalHandlerOptions.NO)
    stopping = Event()
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    for sig in previous:
        signal.signal(sig, lambda _sig, _frame: stopping.set())
    executor = MultiThreadedExecutor(num_threads=3)
    node = None
    try:
        node = MotionDevice()
        executor.add_node(node)
        while rclpy.ok() and not stopping.is_set() and node._thread.is_alive():
            executor.spin_once(timeout_sec=0.05)
    finally:
        if node:
            node.destroy_node()
        executor.shutdown()
        rclpy.try_shutdown()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
