"""ROS 2 Humble transport for the motion protection receiver."""

import math
import signal
from collections.abc import Callable
from dataclasses import fields
from threading import Event
from time import monotonic_ns
from typing import Any

import rclpy
from dogzilla_interfaces.msg import (
    MotionCapabilities,
    MotionChallenge,
    MotionCommand,
    MotionReceipt,
    MotionStatus,
    MotionTarget,
    OperationInput,
    RadarHealth,
)
from dogzilla_interfaces.srv import BindMotionSession, OperatorEvent
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.clock import Clock, ClockType
from rclpy.executors import ExternalShutdownException, SingleThreadedExecutor
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from rclpy.serialization import serialize_message
from rclpy.signals import SignalHandlerOptions
from rclpy.time import Time
from sensor_msgs.msg import LaserScan
from tf2_ros import Buffer, TransformException, TransformListener

from .clearance import Scan
from .protection import MS, NIL, Protection, Settings, key, new_id


class ProtectionNode(Node):
    def __init__(self) -> None:
        super().__init__("motion_protection")
        defaults = Settings()
        self.cfg = Settings(
            **{
                f.name: self.declare_parameter(f.name, getattr(defaults, f.name)).value
                for f in fields(defaults)
            }
        )
        durable = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)
        latest = QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT)
        self.command_pub = self.create_publisher(
            MotionCommand, "motion/command", latest
        )
        self.stop_pub = self.create_publisher(MotionCommand, "motion/stop", 10)
        self.status_pub = self.create_publisher(MotionStatus, "motion/status", durable)
        self.input_pub = self.create_publisher(
            MotionChallenge, "motion/input_challenge", latest
        )
        self.confirmation_pub = self.create_publisher(
            MotionChallenge, "motion/confirmation_challenge", latest
        )
        self.core = Protection(self.cfg, monotonic_ns, self._send)
        self.tf_buffer = Buffer()
        self.tf_listener = TransformListener(self.tf_buffer, self)
        self.create_subscription(LaserScan, "scan", self._scan, latest)
        self.create_subscription(
            MotionCapabilities,
            "motion/capabilities",
            self._update(self.core.capabilities),
            durable,
        )
        self.create_subscription(
            MotionReceipt, "motion/receipt", self._update(self.core.receipt), 32
        )
        self.create_subscription(
            MotionChallenge,
            "motion/command_challenge",
            self._update(self._command_challenge),
            latest,
        )
        self.create_subscription(
            OperationInput, "motion/input", self._update(self._input), latest
        )
        self.create_subscription(
            RadarHealth, "motion/radar_health", self._update(self.core.health), latest
        )
        self.device = self.create_client(BindMotionSession, "motion/bind_device")
        self.create_service(
            BindMotionSession,
            "motion/bind_control",
            self._bind,
            callback_group=ReentrantCallbackGroup(),
        )
        self.create_service(
            OperatorEvent,
            "motion/operator_event",
            self._event,
            callback_group=ReentrantCallbackGroup(),
        )
        self.bind_cache: dict[bytes, tuple[bytes, bool, str]] = {}
        self.pending_key: bytes | None = None
        self.pending_payload = b""
        self.device_request: Any = None
        self.device_future: Any = None
        self.binding_deadline = 0
        self.waiters: list[Any] = []
        self.next_challenge = 0
        # The unconfigured node must still advertise its identity and accept emergency stops.
        period_ms = min(20, max(1, self.cfg.challenge_period_ms or 20))
        self.create_timer(
            period_ms / 1000, self._tick, clock=Clock(clock_type=ClockType.STEADY_TIME)
        )
        self.status_pub.publish(self._status())

    def _status(self) -> MotionStatus:
        state = self.core.status()
        if not self.device.service_is_ready():
            state.bind_token = NIL
        return state

    def _update(self, callback: Callable[[Any], None]) -> Callable[[Any], None]:
        def receive(msg: Any) -> None:
            callback(msg)
            self.status_pub.publish(self._status())

        return receive

    def _input(self, msg: OperationInput) -> None:
        if self.pending_key is None:
            self.core.input(msg)

    def _command_challenge(self, msg: MotionChallenge) -> None:
        if self.pending_key is None:
            self.core.command_challenge(msg)

    def _send(self, msg: MotionCommand) -> None:
        pub = (
            self.stop_pub
            if msg.target.kind in (MotionTarget.STOP_MOVEMENT, MotionTarget.STOP_ALL)
            else self.command_pub
        )
        pub.publish(msg)

    async def _bind(
        self, req: BindMotionSession.Request, res: BindMotionSession.Response
    ) -> BindMotionSession.Response:
        res.request_id = req.request_id
        if req.request_id == NIL:
            res.reason = "BAD_REQUEST"
            return res
        ident = key(req.request_id)
        payload = serialize_message(req)
        cached = self.bind_cache.get(ident)
        if cached:
            res.accepted, res.reason = (
                (cached[1], cached[2])
                if cached[0] == payload
                else (False, "ID_CONFLICT")
            )
            return res
        if self.pending_key is not None and (
            ident != self.pending_key or payload != self.pending_payload
        ):
            res.reason = (
                "ID_CONFLICT" if ident == self.pending_key else "RECOVERY_REQUIRED"
            )
            return res
        if self.pending_key is None:
            if not self.device.service_is_ready():
                res.reason = "CONTROL_LOST"
                return res
            res.reason = self.core.bind_reason(req.session, req.expected_bind_token)
            if res.reason != "OK":
                return res
            self.pending_key = ident
            self.pending_payload = payload
            self.device_request = BindMotionSession.Request(
                session=req.session,
                request_id=new_id(),
                expected_bind_token=self.core.cap.bind_token,
            )
        if not self.device.service_is_ready():
            res.reason = "CONTROL_LOST"
            return res
        if self.device_future is None:
            self.device_future = self.device.call_async(self.device_request)
            self.binding_deadline = (
                monotonic_ns() + max(self.cfg.peer_timeout_ms, 200) * MS
            )
        waiter = rclpy.task.Future(executor=self.executor)
        self.waiters.append(waiter)
        res.accepted, res.reason = await waiter
        return res

    def _binding_progress(self) -> None:
        future = self.device_future
        if future is None:
            return
        if self.device_request.session.device_epoch != self.core.cap.device_epoch:
            accepted, reason = False, "SESSION_MISMATCH"
        elif future.done():
            try:
                answer = future.result()
                if answer.request_id != self.device_request.request_id:
                    raise ValueError("bind response ID")
                accepted, reason = answer.accepted, answer.reason
            except (RuntimeError, ValueError):
                accepted, reason = False, "RESULT_UNKNOWN"
        elif monotonic_ns() >= self.binding_deadline:
            accepted, reason = False, "RESULT_UNKNOWN"
        else:
            return
        if accepted:
            self.core.bound(self.device_request.session)
        if reason != "RESULT_UNKNOWN" and self.pending_key:
            self.bind_cache[self.pending_key] = self.pending_payload, accepted, reason
            self.pending_key = None
        for waiter in self.waiters:
            waiter.set_result((accepted, reason))
        self.waiters.clear()
        if not future.done():
            self.device.remove_pending_request(future)
        self.device_future = None

    def _event(
        self, req: OperatorEvent.Request, res: OperatorEvent.Response
    ) -> OperatorEvent.Response:
        res.event_id = req.event_id
        res.accepted, res.reason = self.core.event(req)
        self.status_pub.publish(self._status())
        return res

    def _scan(self, msg: LaserScan) -> None:
        stamp = Time.from_msg(msg.header.stamp)
        age_ns = self.get_clock().now().nanoseconds - stamp.nanoseconds
        if (
            not msg.header.frame_id
            or not stamp.nanoseconds
            or not 0 <= age_ns < self.cfg.scan_max_age_ms * MS
        ):
            return
        try:
            rotation = self.tf_buffer.lookup_transform(
                "base_link", msg.header.frame_id, stamp
            ).transform.rotation
        except TransformException:
            return
        # Protection thresholds are measured about the laser origin in a horizontal plane.
        if (
            abs(rotation.x) > 1e-5
            or abs(rotation.y) > 1e-5
            or not math.isclose(rotation.z**2 + rotation.w**2, 1.0, abs_tol=1e-5)
        ):
            return
        yaw = 2 * math.atan2(rotation.z, rotation.w)
        scan = Scan(
            stamp.nanoseconds,
            msg.header.frame_id,
            msg.angle_min,
            msg.angle_increment,
            msg.range_min,
            msg.range_max,
            msg.ranges,
            yaw,
        )
        self.core.scan(scan, monotonic_ns() + self.cfg.scan_max_age_ms * MS - age_ns)

    def _tick(self) -> None:
        self._binding_progress()
        self.core.tick()
        now = monotonic_ns()
        if now < self.next_challenge:
            return
        self.next_challenge = now + max(1, self.cfg.challenge_period_ms or 100) * MS
        status = self._status()
        self.status_pub.publish(status)
        if status.session.session_id != NIL and self.cfg.valid():
            self.input_pub.publish(self.core.challenge(MotionChallenge.INPUT))
            if status.pending_rear_ack != NIL or self.core.fault_id != NIL:
                self.confirmation_pub.publish(
                    self.core.challenge(MotionChallenge.CONFIRMATION)
                )


def main(args: list[str] | None = None) -> None:
    rclpy.init(args=args, signal_handler_options=SignalHandlerOptions.NO)
    node = ProtectionNode()
    executor = SingleThreadedExecutor()
    executor.add_node(node)
    stopping = Event()
    previous = {
        sig: signal.signal(sig, lambda _sig, _frame: stopping.set())
        for sig in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        while rclpy.ok() and not stopping.is_set():
            executor.spin_once(timeout_sec=0.05)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        executor.shutdown()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
