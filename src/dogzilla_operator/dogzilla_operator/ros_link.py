"""Humble boundary. Generated message fields are normalized before reaching D."""

from dataclasses import dataclass
from functools import partial
from time import monotonic_ns
from typing import Any
from uuid import UUID

from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from rosidl_runtime_py.set_message import set_message_fields

from dogzilla_interfaces.msg import (
    MotionCapabilities,
    MotionChallenge,
    MotionCommand,
    MotionReceipt,
    MotionStatus,
    OperationInput,
    RadarHealth,
)
from dogzilla_interfaces.srv import BindMotionSession, OperatorEvent

from .link import NIL, LinkState, Record, operator_stop_id
from .session import OperatorSession


def unpack(value: Any) -> Any:
    if hasattr(value, "get_fields_and_field_types"):
        if type(value).__name__ == "UUID":
            return str(UUID(bytes=bytes(value.uuid)))
        return {
            key: unpack(getattr(value, key))
            for key in value.get_fields_and_field_types()
        }
    if isinstance(value, (list, tuple)):
        return [unpack(item) for item in value]
    return value


def pack(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: pack(item) for key, item in value.items()}
    if isinstance(value, list):
        return [pack(item) for item in value]
    if isinstance(value, str) and len(value) == 36:
        try:
            return {"uuid": list(UUID(value).bytes)}
        except ValueError:
            pass
    return value


@dataclass
class Request:
    client: Any
    payload: Any
    identity: str
    key: str
    future: Any = None
    attempt_ns: int = 0


class RosProtection:
    def __init__(self, node: Node, status_ms: int, retry_ms: int):
        self.node = node
        self.status_ns = status_ms * 1000000
        self.retry_ns = retry_ms * 1000000
        self.state = LinkState()
        self.status_at = self.cap_at = self.status_seq = self.cap_rev = 0
        self.retired_protection: set[str] = set()
        self.retired_device: set[str] = set()
        self.current: Record = {}
        self.challenged: tuple[Record, int] | None = None
        self.pending: dict[str, Request] = {}
        self.commands: dict[str, Record] = {}
        self.receipts: dict[str, Record] = {}
        self.stop_id = NIL
        self.stop_command: Record = {}
        self.stop_receipt: Record = {}
        self.sequence = 0
        self.ready = False
        self.reason = "WAITING_FOR_PROTECTION"
        self.bound = False
        self.latest = QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT)
        self.latched = QoSProfile(
            depth=1,
            durability=DurabilityPolicy.TRANSIENT_LOCAL,
            reliability=ReliabilityPolicy.RELIABLE,
        )
        self.publisher = node.create_publisher(
            OperationInput, "motion/input", self.latest
        )
        self.bind_client = node.create_client(BindMotionSession, "motion/bind_control")
        self.event_client = node.create_client(OperatorEvent, "motion/operator_event")

    def attach(self, session: OperatorSession) -> None:
        self.session = session
        subscriptions = (
            (MotionStatus, "status", self._status, self.latched),
            (MotionCapabilities, "capabilities", self._capabilities, self.latched),
            (MotionCommand, "command", self._command, self.latest),
            (MotionCommand, "stop", self._command, 10),
            (MotionReceipt, "receipt", self._receipt, 32),
            (MotionChallenge, "input_challenge", self._input, self.latest),
            (
                MotionChallenge,
                "confirmation_challenge",
                self._confirmation,
                self.latest,
            ),
            (RadarHealth, "radar_health", self._radar, self.latest),
        )
        for message_type, topic, callback, qos in subscriptions:
            self.node.create_subscription(
                message_type, "motion/" + topic, partial(self._receive, callback), qos
            )

    def _receive(self, callback: Any, message: Any) -> None:
        with self.session.lock:
            callback(unpack(message))

    def read(self) -> LinkState:
        now = monotonic_ns()
        status_fresh = bool(self.status_at and now - self.status_at < self.status_ns)
        caps_fresh = bool(self.cap_at and now - self.cap_at < self.status_ns)
        reporting = "CURRENT" if caps_fresh else "A_REPORT_STALE"
        if self.cap_at and reporting != self.state.reporting:
            self.node.get_logger().info(
                f"{reporting} device_epoch={self.state.device_epoch} "
                f"session_id={self.current.get('session_id', NIL)}"
            )
        self.state.reporting = reporting
        # Loss of only the direct A report is displayed. C independently checks C→A.
        self.state.ready = bool(
            status_fresh
            and self.ready
            and self.current
            and self.bound
            and self.state.session == self.current
            and self.current["device_epoch"] == self.state.device_epoch
        )
        self.state.reason = self.reason if status_fresh else "C_STATUS_STALE"
        if not status_fresh:
            self.state.bind_token = NIL
        if self.state.radar_permission_id != NIL:
            self.state.radar_remaining_ns = max(0, self.permission_until - now)
        command = self.commands.get(self.state.last_command_id, {})
        receipt = self.receipts.get(self.state.last_receipt_event_id, {})
        if (
            command
            and receipt
            and receipt["command_id"] == self.state.last_command_id
            and receipt["command_sequence"] == command["sequence"]
        ):
            previous = self.state.receipt
            if (
                previous.get("command_id") != self.state.last_command_id
                or previous["stage"] <= receipt["stage"]
            ):
                self.state.receipt = receipt
        else:
            self.state.receipt = {}
        self.state.command = command
        return self.state

    def _status(self, value: Record) -> None:
        session = value["session"]
        epoch = session["protection_epoch"]
        if session["version"] != 1 or epoch in self.retired_protection or epoch == NIL:
            return
        if epoch != self.state.protection_epoch:
            self.retired_protection.add(self.state.protection_epoch)
            self.status_seq = 0
        if value["sequence"] <= self.status_seq:
            return
        self.status_seq = value["sequence"]
        self.status_at = monotonic_ns()
        if (
            self.current
            and self.state.session == self.current
            and session != self.current
        ):
            self.state.bind_failed = True
        if session == self.current:
            self.state.last_command_id, self.state.last_receipt_event_id = (
                value["last_command_id"],
                value["last_receipt_event_id"],
            )
        else:
            self.state.last_command_id = self.state.last_receipt_event_id = NIL
        self.state.session = session
        self.state.protection_epoch = epoch
        self.state.bind_token = value["bind_token"]
        self.ready = value["ready"] and not value["recovery_required"]
        self.reason = value["reason"]
        self.state.refresh_operation = (
            value["operation_id"]
            if not value["ready"]
            and not value["recovery_required"]
            and value["reason"] in ("OBSTACLE", "TREAD_SPACE_UNKNOWN", "CLEAR")
            else NIL
        )
        self.state.alerts = value["alerts"]
        self.state.radar_fault_id = next(
            (a["alert_id"] for a in value["alerts"] if a["code"] == "RADAR_FAULT"), NIL
        )
        self.state.hide_forward_key = value["hide_forward_key"]
        self.state.pending_rear_ack = value["pending_rear_ack"]
        self.state.operation_id = value["operation_id"]
        self.state.radar_permission_id = value["radar_permission_id"]
        self.permission_until = self.status_at + value["radar_permission_remaining_ns"]

    def _capabilities(self, value: Record) -> None:
        epoch = value["device_epoch"]
        if (
            value["version"] != 1
            or not value["revision"]
            or epoch == NIL
            or epoch in self.retired_device
        ):
            return
        if epoch != self.state.device_epoch:
            self.retired_device.add(self.state.device_epoch)
            self.cap_rev = 0
            self.state.device_radar_fault_id = NIL
        if value["revision"] < self.cap_rev:
            return
        self.state.device_epoch = epoch
        self.cap_at = monotonic_ns()
        self.cap_rev = value["revision"]

    @staticmethod
    def _remember(cache: dict[str, Record], identity: str, value: Record) -> None:
        cache[identity] = value
        if len(cache) > 128:
            del cache[next(iter(cache))]

    def _command(self, value: Record) -> None:
        if value["session"] != self.current:
            return
        self._remember(self.commands, value["command_id"], value)
        if value["command_id"] == self.stop_id:
            self.stop_command = value

    def _receipt(self, value: Record) -> None:
        if value["session"] != self.current:
            return
        if value["device_initiated"] and value["stop_scope"] == 5:
            # A originates this stop outside C's command sequence space.
            previous = self.state.device_stop
            if (
                previous.get("command_id") != value["command_id"]
                or previous["stage"] <= value["stage"]
            ):
                self.state.device_stop = value
            return
        if value["command_id"] == self.stop_id and (
            not self.stop_receipt or self.stop_receipt["stage"] < 4
        ):
            self.stop_receipt = value
        self._remember(self.receipts, value["event_id"], value)

    def proof(self, command_id: str) -> tuple[Record, Record]:
        return (
            (self.stop_command, self.stop_receipt)
            if command_id == self.stop_id
            else ({}, {})
        )

    def _radar(self, value: Record) -> None:
        if value["device_epoch"] == self.state.device_epoch:
            self.state.device_radar_fault_id = (
                value["fault_id"] if value["health"] == 2 else NIL
            )

    def _input(self, challenge: Record) -> None:
        if (
            not self.current
            or challenge["session"] != self.current
            or challenge["purpose"] != 1
            or challenge["token"] == NIL
            or not challenge["window_ns"]
        ):
            return
        snapshot = self.session.input_snapshot()
        self.sequence += 1
        payload = {
            "session": self.current,
            "sequence": self.sequence,
            "operation_id": snapshot["operation_id"],
            "observation_id": snapshot["observation_id"],
            "observation_mode": snapshot["observation_mode"],
            "external_holds": snapshot["external_holds"],
            "lease": {
                "token": challenge["token"],
                "remaining_ns": min(challenge["window_ns"], snapshot["remaining_ns"]),
            },
        }
        for field, kind in (("translation", 1), ("rotation", 2)):
            profile = snapshot[field]
            payload[field + "_valid"] = bool(profile)
            payload[field] = (
                {"kind": kind, "representation": 1, "profile": profile}
                if profile
                else {}
            )
        message = OperationInput()
        set_message_fields(message, pack(payload))
        self.publisher.publish(message)

    def _confirmation(self, challenge: Record) -> None:
        if (
            challenge["session"] == self.current
            and challenge["purpose"] == 3
            and challenge["token"] != NIL
            and challenge["window_ns"]
        ):
            self.challenged = challenge, monotonic_ns()

    def bind(self, session: Record, request_id: str, token: str) -> None:
        self.commands.clear()
        self.receipts.clear()
        self.state.last_command_id = self.state.last_receipt_event_id = NIL
        self.current = session
        self.bound = False
        self.state.bind_failed = False
        self.challenged = None
        self.pending.clear()
        self.state.command, self.state.receipt, self.state.device_stop = {}, {}, {}
        self.sequence = 0
        request = BindMotionSession.Request()
        set_message_fields(
            request,
            pack(
                {
                    "session": session,
                    "request_id": request_id,
                    "expected_bind_token": token,
                }
            ),
        )
        self.pending["bind"] = Request(
            self.bind_client, request, request_id, "request_id"
        )
        self.service_tick()

    def event(
        self,
        session: Record,
        requester: str,
        operation: str,
        event_id: str,
        kind: int,
        alert: str = NIL,
        authorization: str = NIL,
    ) -> None:
        request = OperatorEvent.Request()
        payload = {
            "session": session,
            "requester_id": requester,
            "operation_id": operation,
            "event_id": event_id,
            "alert_id": alert,
            "human_authorization_id": authorization,
            "kind": kind,
        }
        if kind == 1:
            self.stop_id = operator_stop_id(event_id)
            self.stop_command, self.stop_receipt = {}, {}
        else:
            if self.challenged is None:
                self.state.service_result = {
                    "event_id": event_id,
                    "accepted": False,
                    "reason": "CONFIRMATION_CHALLENGE_REQUIRED",
                }
                return
            challenge, received = self.challenged
            self.challenged = None
            remaining = (
                challenge["window_ns"]
                - (monotonic_ns() - received)
                - self.session.margin_ns
            )
            if remaining <= 0:
                self.state.service_result = {
                    "event_id": event_id,
                    "accepted": False,
                    "reason": "CONFIRMATION_CHALLENGE_EXPIRED",
                }
                return
            payload["lease"] = {"token": challenge["token"], "remaining_ns": remaining}
        set_message_fields(request, pack(payload))
        self.pending[str(kind)] = Request(
            self.event_client, request, event_id, "event_id"
        )
        self.service_tick()

    def service_tick(self) -> None:
        with self.session.lock:
            now = monotonic_ns()
            for key, request in list(self.pending.items()):
                if request.future is not None and request.future.done():
                    exc = request.future.exception()
                    if exc is not None:
                        self.node.get_logger().warning(
                            f"Service response unavailable: {exc}"
                        )
                    else:
                        response = unpack(request.future.result())
                        if response.get(request.key) == request.identity:
                            if key == "bind":
                                self.bound = response["accepted"]
                                self.state.bind_failed = not self.bound
                            self.state.service_result = response
                            del self.pending[key]
                            continue
                if (
                    now - request.attempt_ns >= self.retry_ns
                    and request.client.service_is_ready()
                ):
                    if request.future is not None and not request.future.done():
                        request.client.remove_pending_request(request.future)
                    request.future = request.client.call_async(request.payload)
                    request.attempt_ns = now
