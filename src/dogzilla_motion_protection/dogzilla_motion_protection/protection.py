"""Protocol v1 receiver and command producer. All deadlines are C-local monotonic ns."""

import math
import uuid
from collections.abc import Callable
from dataclasses import dataclass, fields

from rclpy.serialization import serialize_message
from unique_identifier_msgs.msg import UUID

from dogzilla_interfaces.msg import (
    AxisWrite,
    MotionAlert,
    MotionCapabilities,
    MotionChallenge,
    MotionCommand,
    MotionLease,
    MotionProfile,
    MotionReceipt,
    MotionSession,
    MotionStatus,
    MotionTarget,
    OperationInput,
    RadarHealth,
)
from dogzilla_interfaces.srv import OperatorEvent

from .clearance import Scan

MS = 1_000_000
T = MotionTarget
NIL = UUID()


def new_id() -> UUID:
    return UUID(uuid=list(uuid.uuid4().bytes))


def key(value: UUID) -> bytes:
    return bytes(value.uuid)


@dataclass(frozen=True)
class Settings:
    challenge_period_ms: int = 0
    challenge_window_ms: int = 0
    peer_timeout_ms: int = 0
    type_change_pause_ms: int = 0
    radar_permission_ms: int = 0
    tread_max_duration_ms: int = 0
    recovery_settle_ms: int = 0
    scan_max_age_ms: int = 0
    radar_recovery_ms: int = 0
    clock_margin_ms: int = 0
    rear_stop_m: float = 0.0
    rear_resume_m: float = 0.0
    turn_stop_m: float = 0.0
    turn_resume_m: float = 0.0
    translation_stop_m: float = 0.0
    tread_envelope_m: float = 0.0
    tread_drift_m: float = 0.0
    max_ray_gap_rad: float = 0.0

    def valid(self) -> bool:
        return (
            all(
                math.isfinite(getattr(self, f.name)) and getattr(self, f.name) > 0
                for f in fields(self)
            )
            and all(
                getattr(self, f.name) <= (2**64 - 1) // MS
                for f in fields(self)
                if f.name.endswith("_ms")
            )
            and self.rear_resume_m > self.rear_stop_m
            and self.turn_resume_m > self.turn_stop_m
            and self.clock_margin_ms
            < min(self.challenge_window_ms, self.peer_timeout_ms)
            and self.max_ray_gap_rad < math.pi / 2
        )


class Protection:
    def __init__(
        self,
        settings: Settings,
        now: Callable[[], int],
        send: Callable[[MotionCommand], None],
    ):
        self.cfg = settings
        self.now = now
        self.send = send
        self.epoch = new_id()
        self.token = new_id()
        self.session = MotionSession(version=1, protection_epoch=self.epoch)
        self.old_devices: set[bytes] = set()
        self.used_sessions: set[bytes] = set()
        self.cap = MotionCapabilities()
        self.cap_until = 0
        self.status_sequence = 0
        self._reset()

    def _reset(self) -> None:
        self.tokens: dict[tuple[int, bytes], int] = {}
        self.retired: set[bytes] = set()
        self.events: dict[bytes, tuple[bytes, bool, str]] = {}
        self.last_input_sequence = 0
        self.sequence = 0
        self.input_until = 0
        self.operation = NIL
        self.requested = T()
        self.neutral_needed = True
        self.recovery = True
        self.settle_until = 0
        self.active: MotionCommand | None = None
        self.pending: MotionCommand | None = None
        self.last_command_id = NIL
        self.last_receipt_id = NIL
        self.last_receipt_stage = 0
        self.holds: list[MotionAlert] = []
        self.reason = "RECOVERY_REQUIRED"
        self.last_scan: Scan | None = None
        self.scan_until = 0
        self.health_msg = RadarHealth()
        self.health_until = 0
        self.started = 0
        self.stop_terminal_failure = False
        self.active_mask = 0
        self.paired: Scan | None = None
        self.paired_until = 0
        self.paired_at = 0
        self.healthy_since: int | None = None
        self.turn_blocked = False
        self.last_kind = T.NONE
        self.stopped_at = 0
        self.segment_limit = 0
        self.fault_operation = NIL
        self.fault_id = NIL
        self.fault_class = ""
        self.permission = NIL
        self.permission_class = ""
        self.permission_until = 0
        self.rear_pending = NIL
        self.rear_blocked = False
        self.rear_alert = NIL
        self.local_alerts: dict[str, MotionAlert] = {}
        self.last_good_scan: Scan | None = None
        self.last_good_until = 0
        self.command_tokens: dict[bytes, int] = {}
        self.stop_wait_until = 0
        self.retry_at = 0
        self.stop_attempts = 0

    def capabilities(self, cap: MotionCapabilities) -> None:
        if cap.device_epoch == NIL or key(cap.device_epoch) in self.old_devices:
            return
        if (
            cap.device_epoch == self.cap.device_epoch
            and cap.revision < self.cap.revision
        ):
            return
        if self.cap.device_epoch != NIL and self.cap.device_epoch != cap.device_epoch:
            self.old_devices.add(key(self.cap.device_epoch))
        if (
            self.session.session_id != NIL
            and cap.device_epoch != self.session.device_epoch
        ):
            self._unbind("CAPABILITY_CHANGED")
        if self.session.session_id != NIL and (
            cap.device_epoch != self.session.device_epoch
            or cap.revision != self.cap.revision
            or not cap.exclusive_control
            or cap.recovery_required
            or cap.fault_level >= 2
        ):
            self._invalidate("CAPABILITY_CHANGED")
        self.cap = cap
        self.cap_until = self.now() + self.cfg.peer_timeout_ms * MS
        if self.session.session_id != NIL:
            self._radar_state()
            self._plan()

    def bind_reason(self, session: MotionSession, token: UUID) -> str:
        if session.version != 1 or self.cap.version != 1:
            return "VERSION_MISMATCH"
        if (
            token != self.token
            or key(session.session_id) in self.used_sessions
            or self.cap.bind_token == NIL
            or session.protection_epoch != self.epoch
            or session.device_epoch != self.cap.device_epoch
            or any(
                getattr(session, name) == NIL
                for name in ("session_id", "owner_id", "operator_epoch", "device_epoch")
            )
        ):
            return "SESSION_MISMATCH"
        if self.active or self.pending or self.operation != NIL:
            return "RECOVERY_REQUIRED"
        return "OK"

    def bound(self, session: MotionSession) -> None:
        self._reset()
        self.session = session
        self.used_sessions.add(key(session.session_id))
        self.token = new_id()
        self._stop("RECOVERY_REQUIRED")

    def _unbind(self, reason: str) -> None:
        self._reset()
        self.session = MotionSession(version=1, protection_epoch=self.epoch)
        self.token = new_id()
        self.reason = reason

    def _retire(self) -> None:
        if self.operation != NIL:
            self.retired.add(key(self.operation))
        self.operation = NIL
        self.requested = T()
        self.neutral_needed = True

    def _invalidate(self, reason: str) -> None:
        self._retire()
        self.recovery = True
        self._stop(reason)

    def _stop(
        self,
        reason: str,
        command_id: UUID | None = None,
        successor: int = T.NONE,
        *,
        revoked_operation: UUID | None = None,
    ) -> None:
        self.reason = reason
        if (
            self.pending is not None
            and command_id is None
            and (self.pending.target.kind == T.STOP_ALL or successor == T.TREAD)
        ):
            return
        self.sequence += 1
        stop = MotionCommand(
            session=self.session,
            sequence=self.sequence,
            command_id=command_id or new_id(),
            operation_id=revoked_operation
            if revoked_operation is not None
            else self.operation,
            capability_revision=self.cap.revision,
            target=T(kind=T.STOP_MOVEMENT if successor == T.TREAD else T.STOP_ALL),
            successor_kind=successor,
            stop_through_sequence=self.sequence,
            reason=reason,
        )
        if self.active:
            stop.operation_id = self.active.operation_id
            stop.stopped_command_id = self.active.command_id
            stop.stopped_segment_id = self.active.segment_id
            stop.stopped_kind = self.active.target.kind
        self.retry_at = self.now() + self.cfg.challenge_period_ms * MS
        self.stop_attempts = 1
        self.stop_wait_until = (
            self.now()
            + max(self.cfg.peer_timeout_ms, self.cfg.challenge_period_ms) * MS
        )
        self.stop_terminal_failure = False
        self.pending = stop
        self.last_command_id = stop.command_id
        self.last_receipt_id, self.last_receipt_stage = NIL, 0
        self.send(stop)

    def receipt(self, msg: MotionReceipt) -> None:
        if msg.session != self.session or msg.event_id == NIL:
            return
        if (
            self.active
            and msg.command_id == self.active.command_id
            and msg.command_sequence == self.active.sequence
            and msg.command_id == self.last_command_id
            and msg.stage >= self.last_receipt_stage
        ):
            self.last_receipt_id, self.last_receipt_stage = msg.event_id, msg.stage
        if msg.device_initiated and msg.stop_scope == T.STOP_ALL:
            self._unbind(msg.reason or "COMMAND_TIMEOUT")
            return
        if (
            self.active
            and msg.segment_id == self.active.segment_id
            and msg.stage
            in (MotionReceipt.UNKNOWN, MotionReceipt.FAILED, MotionReceipt.REJECTED)
        ):
            self._invalidate(msg.reason or "WRITE_UNKNOWN")
            return
        stop = self.pending
        if not stop or msg.command_id != stop.command_id:
            return
        if (
            msg.capability_revision != stop.capability_revision
            or msg.command_sequence != stop.sequence
            or msg.stop_scope != stop.target.kind
            or msg.stop_through_sequence != stop.sequence
            or msg.stopped_segment_id != stop.stopped_segment_id
            or msg.stopped_command_id != stop.stopped_command_id
            or msg.stopped_kind != stop.stopped_kind
            or msg.operation_id != stop.operation_id
            or msg.segment_id != stop.segment_id
        ):
            return
        if msg.stage >= self.last_receipt_stage:
            self.last_receipt_id, self.last_receipt_stage = msg.event_id, msg.stage
        if msg.stage in (
            MotionReceipt.FAILED,
            MotionReceipt.UNKNOWN,
            MotionReceipt.REJECTED,
        ):
            self.stop_terminal_failure = True
            self.recovery = True
            self._retire()
            self.reason = msg.reason or "WRITE_UNKNOWN"
            return
        if self.stop_terminal_failure or msg.stage != MotionReceipt.WRITTEN:
            return
        required = 15 if stop.target.kind == T.STOP_ALL else self.active_mask
        axes = [w.axis for w in msg.writes]
        if stop.target.kind != T.STOP_ALL:
            axes.sort()
        if axes != [axis for axis in (1, 2, 4, 8) if required & axis] or any(
            w.outcome != AxisWrite.COMPLETE
            or w.expected_bytes == 0
            or w.written_bytes != w.expected_bytes
            for w in msg.writes
        ):
            return
        if self.active and self.active.target.kind in (T.TRANSLATE, T.TURN):
            self.last_kind = self.active.target.kind
            self.stopped_at = self.now()
        self.pending = self.active = None
        if self.recovery:
            self.recovery = False
            self.reason = "RELEASED"
            self.settle_until = self.now() + self.cfg.recovery_settle_ms * MS

    def challenge(self, purpose: int) -> MotionChallenge:
        now = self.now()
        window = self.cfg.challenge_window_ms * MS
        self.tokens = {k: t for k, t in self.tokens.items() if t + window > now}
        token = new_id()
        self.tokens[purpose, key(token)] = now
        return MotionChallenge(
            session=self.session, purpose=purpose, token=token, window_ns=window
        )

    def _deadline(self, purpose: int, lease: MotionLease) -> int:
        issued = self.tokens.pop((purpose, key(lease.token)), None)
        if issued is None:
            return 0
        return (
            issued
            + min(
                self.cfg.challenge_window_ms * MS,
                lease.remaining_ns,
                self.cfg.peer_timeout_ms * MS,
            )
            - self.cfg.clock_margin_ms * MS
        )

    def _configured(self) -> bool:
        return (
            self.cfg.valid()
            and self.cap.version == 1
            and self.cap.revision > 0
            and self.cap.exclusive_control
            and self.cap.body_frame == "base_link"
            and self.cap.device_epoch == self.session.device_epoch
            and self.cap.fault_level < 2
            and not self.cap.recovery_required
            and self.now() < self.cap_until
            and any(
                p.availability == MotionProfile.READY and p.max_segment_ns > 0
                for p in self.cap.profiles
            )
        )

    def status(self) -> MotionStatus:
        self.status_sequence += 1
        ready = bool(
            self.session.session_id != NIL
            and self._configured()
            and not self.recovery
            and not self.neutral_needed
            and self.now() >= self.settle_until
            and not self.pending
            and (self._radar_ok() or self._explicit_fault())
            and not self.holds
        )
        alerts = list(self.holds)
        if self.fault_id != NIL:
            alerts.append(
                MotionAlert(
                    code="RADAR_FAULT",
                    alert_id=self.fault_id,
                    note="雷达不可用，避障未生效",
                )
            )
        if self.rear_blocked or self.rear_pending != NIL:
            alerts.append(
                MotionAlert(
                    code="REAR_TOO_CLOSE",
                    alert_id=self.rear_alert,
                    note="距离后方障碍物太近，请确认",
                )
            )
        reason = self.reason if self.cfg.valid() else "CONFIGURATION_REQUIRED"
        if (
            self.session.session_id != NIL
            and self.cfg.valid()
            and not self._configured()
            and reason in ("OK", "CLEAR", "RELEASED")
        ):
            reason = "CAPABILITY_UNVERIFIED"
        if (
            self.session.session_id != NIL
            and not self._radar_ok()
            and not self._explicit_fault()
            and reason in ("CLEAR", "RELEASED", "OK", "RADAR_FAULT")
        ):
            reason = "SCAN_UNAVAILABLE"
        if self.holds:
            reason = self.holds[0].code
        elif self.rear_pending != NIL:
            reason = "REAR_TOO_CLOSE"
        elif self.fault_id != NIL and reason in ("CLEAR", "RELEASED", "OK"):
            reason = "RADAR_FAULT"
        if reason not in ("OK", "CLEAR", "RELEASED") and all(
            a.code != reason for a in alerts
        ):
            alert = self.local_alerts.get(reason) or MotionAlert(
                code=reason, alert_id=new_id()
            )
            self.local_alerts = {reason: alert}
            alerts.append(alert)
        else:
            self.local_alerts.clear()
        return MotionStatus(
            session=self.session,
            bind_token=self.token
            if self.cap.version == 1 and self.now() < self.cap_until
            else NIL,
            sequence=self.status_sequence,
            ready=ready,
            recovery_required=self.recovery,
            reason=reason,
            operation_id=self.operation,
            last_command_id=self.last_command_id,
            last_receipt_event_id=self.last_receipt_id,
            alerts=alerts,
            pending_rear_ack=self.rear_pending,
            hide_forward_key=self.rear_blocked or self.rear_pending != NIL,
            radar_permission_id=self.permission,
            radar_fault_class=self.fault_class,
            radar_permission_remaining_ns=max(0, self.permission_until - self.now()),
        )

    def scan(self, scan: Scan, valid_until: int) -> None:
        if self.last_scan is not None and scan.stamp_ns <= self.last_scan.stamp_ns:
            return
        self.last_scan = scan
        self.scan_until = valid_until
        self._pair()

    def health(self, msg: RadarHealth) -> None:
        if (
            msg.device_epoch == self.session.device_epoch
            and msg.sequence > self.health_msg.sequence
        ):
            self.health_msg = msg
            self.health_until = self.now() + self.cfg.scan_max_age_ms * MS
            self._pair()

    def _pair(self) -> None:
        h = self.health_msg
        scan = self.last_scan
        if h.health != RadarHealth.HEALTHY:
            self.paired = None
            self.healthy_since = None
        elif (
            scan is not None
            and h.has_scan
            and h.scan_header.frame_id == scan.frame
            and (
                h.scan_header.stamp.sec * 1_000_000_000 + h.scan_header.stamp.nanosec
                == scan.stamp_ns
            )
        ):
            if self.paired is None or self.now() >= self.paired_until:
                self.healthy_since = self.now()
            if self.paired is None or self.paired.stamp_ns != scan.stamp_ns:
                self.paired_at = self.now()
            self.paired = scan
            self.paired_until = min(self.health_until, self.scan_until)
            self._rear()
            self.last_good_scan = scan
            self.last_good_until = self.paired_until
        self._radar_state()
        self._plan()

    def _radar_state(self) -> None:
        h = self.health_msg
        if self._explicit_fault():
            if self.fault_id != h.fault_id or self.fault_class != h.fault_class:
                had_fault = self.fault_id != NIL
                self.fault_id, self.fault_class = h.fault_id, h.fault_class
                self.fault_operation = self.operation
                if self.operation != NIL:
                    self._stop("RADAR_FAULT")
                    if had_fault or self._permitted():
                        self._retire()
                        self.fault_operation = NIL
        else:
            self.fault_id, self.fault_class, self.fault_operation = NIL, "", NIL
            if not self._radar_ok() and self.operation != NIL:
                self._stop("SCAN_UNAVAILABLE")
                self._retire()
        if self.permission != NIL and self.now() >= self.permission_until:
            self.permission = NIL
            if self.fault_id != NIL:
                if self.operation != NIL:
                    self._stop("RADAR_FAULT")
                self._retire()

    def _explicit_fault(self) -> bool:
        h = self.health_msg
        return (
            h.health == RadarHealth.FAULT
            and h.fault_id != NIL
            and bool(h.fault_class)
            and self.now() < self.health_until
        )

    def _permitted(self) -> bool:
        return (
            self._explicit_fault()
            and self.permission != NIL
            and self.permission_class == self.fault_class
            and self.now() < self.permission_until
        )

    def _radar_ok(self) -> bool:
        return (
            self.cap.fault_level == 0
            and self.paired is not None
            and self.now() < self.paired_until
            and self.healthy_since is not None
            and self.paired_at >= self.healthy_since + self.cfg.radar_recovery_ms * MS
        )

    def _rear(self) -> None:
        if not self.paired or self.now() >= self.paired_until:
            return
        distance, complete = self.paired.minimum(math.pi, self.cfg.max_ray_gap_rad)
        if distance <= self.cfg.rear_stop_m and not self.rear_blocked:
            self.rear_blocked = True
            self.rear_alert = self.rear_pending = new_id()
            self._stop("REAR_TOO_CLOSE")
            self._retire()
        elif complete and distance >= self.cfg.rear_resume_m:
            self.rear_blocked = False

    def _direction(self) -> float | None:
        if self.requested.representation == T.SI:
            return math.atan2(self.requested.vy_m_s, self.requested.vx_m_s)
        return {
            "forward_low": 0.0,
            "forward_left_low": math.pi / 4,
            "left_low": math.pi / 2,
            "backward_left_low": 3 * math.pi / 4,
            "backward_low": math.pi,
            "backward_right_low": -3 * math.pi / 4,
            "right_low": -math.pi / 2,
            "forward_right_low": -math.pi / 4,
        }.get(self.requested.profile)

    def _select(self) -> tuple[MotionTarget | None, str]:
        if self.rear_pending != NIL:
            return None, "REAR_TOO_CLOSE"
        if not self._radar_ok() or self.paired is None:
            if self._permitted():
                return self.requested, "RADAR_FAULT"
            if (
                self.operation == self.fault_operation
                and self.last_good_scan
                and self.now() < self.last_good_until
            ):
                whole, known = self.last_good_scan.minimum(
                    None, self.cfg.max_ray_gap_rad
                )
                if (
                    known
                    and not self.rear_blocked
                    and whole > self.cfg.tread_envelope_m + self.cfg.tread_drift_m
                ):
                    return T(
                        kind=T.TREAD, representation=T.NAMED, profile="tread_low"
                    ), "RADAR_FAULT"
            return None, "RADAR_FAULT"
        whole, full = self.paired.minimum(None, self.cfg.max_ray_gap_rad)
        if self.requested.kind == T.TURN:
            if not full or whole <= self.cfg.turn_stop_m:
                self.turn_blocked = True
            elif whole >= self.cfg.turn_resume_m:
                self.turn_blocked = False
            permitted = not self.turn_blocked
        else:
            direction = self._direction()
            if direction is None:
                return None, "REJECTED_UNEXECUTABLE"
            closest, known = self.paired.minimum(direction, self.cfg.max_ray_gap_rad)
            permitted = known and closest > self.cfg.translation_stop_m
        if permitted:
            return self.requested, "CLEAR"
        if not full:
            return None, "SCAN_COVERAGE_UNKNOWN"
        if (
            self.rear_blocked
            or whole <= self.cfg.tread_envelope_m + self.cfg.tread_drift_m
        ):
            return None, "TREAD_SPACE_UNKNOWN"
        return T(kind=T.TREAD, representation=T.NAMED, profile="tread_low"), "OBSTACLE"

    def _profile(self, target: MotionTarget) -> MotionProfile | None:
        return next(
            (
                p
                for p in self.cap.profiles
                if p.target == target
                and p.availability == MotionProfile.READY
                and p.max_segment_ns > 0
                and 0 < p.axis_mask <= 15
            ),
            None,
        )

    def _plan(self) -> MotionProfile | None:
        if self.session.session_id == NIL or self.operation == NIL:
            return None
        if self.now() >= self.input_until:
            self._stop("INPUT_TIMEOUT")
            self._retire()
            return None
        if self.active and not self.pending and self.now() >= self.segment_limit:
            self._stop(
                "TREAD_LIMIT" if self.active.target.kind == T.TREAD else "EXPIRED"
            )
            self._retire()
            return None
        if not self._configured():
            self._invalidate("CAPABILITY_UNVERIFIED")
            return None
        if self.holds or self.recovery or self.neutral_needed:
            return None
        if self._profile(self.requested) is None:
            candidate, reason = None, "CAPABILITY_UNVERIFIED"
        else:
            candidate, reason = self._select()
        if reason == "SCAN_COVERAGE_UNKNOWN":
            self._invalidate("TREAD_SPACE_UNKNOWN")
            return None
        if self.pending:
            return None
        profile = self._profile(candidate) if candidate else None
        if candidate and not profile:
            reason = "CAPABILITY_UNVERIFIED"
        self.reason = reason
        if self.active and (not profile or self.active.target != candidate):
            scoped = (
                profile is not None
                and candidate is not None
                and candidate.kind == T.TREAD
                and any(
                    tr.previous == self.active.target
                    and tr.following == candidate
                    and tr.clear_mask == self.active_mask
                    for tr in self.cap.transitions
                )
            )
            self._stop(reason, successor=T.TREAD if scoped else T.NONE)
            return None
        if (
            candidate
            and candidate.kind in (T.TRANSLATE, T.TURN)
            and self.last_kind not in (T.NONE, candidate.kind)
            and self.now() < self.stopped_at + self.cfg.type_change_pause_ms * MS
        ):
            self.reason = "TYPE_CHANGE_PAUSE"
            return None
        return profile

    def tick(self) -> None:
        if self.session.session_id == NIL:
            return
        if self.input_until and self.now() >= self.input_until:
            self._stop("INPUT_TIMEOUT")
            self._retire()
            self.input_until = 0
        self._radar_state()
        if self.pending and self.now() >= self.retry_at:
            if self.stop_attempts < 3:
                self.send(self.pending)
                self.stop_attempts += 1
                self.retry_at = self.now() + self.cfg.challenge_period_ms * MS
            elif self.now() >= self.stop_wait_until:
                self.stop_terminal_failure = True
                self.reason = "WRITE_UNKNOWN"
                self.recovery = True
                self._retire()
        self._plan()

    @staticmethod
    def _valid_input(msg: OperationInput) -> bool:
        for valid, t, kind in (
            (msg.translation_valid, msg.translation, T.TRANSLATE),
            (msg.rotation_valid, msg.rotation, T.TURN),
        ):
            if not valid:
                if t != T():
                    return False
                continue
            components = (t.vx_m_s, t.vy_m_s, t.wz_rad_s)
            if t.kind != kind or not all(math.isfinite(v) for v in components):
                return False
            if t.representation == T.NAMED:
                if not t.profile or any(components):
                    return False
            elif t.representation == T.SI and not t.profile:
                if (
                    kind == T.TURN
                    and (t.vx_m_s or t.vy_m_s or not t.wz_rad_s)
                    or kind == T.TRANSLATE
                    and (t.wz_rad_s or not (t.vx_m_s or t.vy_m_s))
                ):
                    return False
            else:
                return False
        if any(not a.code or a.alert_id == NIL for a in msg.external_holds):
            return False
        if not (msg.translation_valid or msg.rotation_valid):
            return (
                msg.operation_id == NIL
                and msg.observation_mode == OperationInput.NEUTRAL
                and msg.observation_id == NIL
            )
        return msg.operation_id != NIL and (
            msg.observation_mode == OperationInput.DIRECT_HUMAN
            and msg.observation_id == NIL
            or msg.observation_mode == OperationInput.IMAGE_AGENT
            and msg.observation_id != NIL
        )

    def input(self, msg: OperationInput) -> None:
        if (
            msg.session != self.session
            or self.session.session_id == NIL
            or msg.sequence <= self.last_input_sequence
        ):
            return
        lease = msg.lease
        if (
            not msg.translation_valid
            and not msg.rotation_valid
            and msg.operation_id == NIL
            and not lease.remaining_ns
        ):
            lease = MotionLease(
                token=lease.token, remaining_ns=self.cfg.challenge_window_ms * MS
            )
        deadline = self._deadline(MotionChallenge.INPUT, lease)
        if deadline <= self.now():
            return
        if self.operation != NIL and self.now() >= self.input_until:
            self._stop("INPUT_TIMEOUT")
            self._retire()
        self.last_input_sequence = msg.sequence
        if not self._valid_input(msg):
            self._stop("BAD_REQUEST")
            self._retire()
            return
        self.input_until = deadline
        previous_holds = self.holds
        self.holds = list(msg.external_holds)
        if self.holds or previous_holds:
            if self.operation != NIL:
                self._stop(self.holds[0].code if self.holds else "RELEASED")
            self._retire()
            if msg.operation_id != NIL:
                self.retired.add(key(msg.operation_id))
            if self.holds:
                return
        if (
            not msg.translation_valid
            and not msg.rotation_valid
            and msg.operation_id == NIL
        ):
            if self.operation != NIL:
                self._stop("RELEASED")
            self._retire()
            self.neutral_needed = False
            if not self.pending:
                self.reason = "RELEASED"
            return
        if self.operation == NIL and (
            self.recovery
            or self.pending
            or self.now() < self.settle_until
            or self.neutral_needed
        ):
            self.retired.add(key(msg.operation_id))
            self.neutral_needed = True
            return
        if self.holds or self.neutral_needed or key(msg.operation_id) in self.retired:
            return
        if self.operation != NIL and self.operation != msg.operation_id:
            self._stop("STALE_OPERATION")
            self._retire()
            self.retired.add(key(msg.operation_id))
            return
        if not self._radar_ok() and not self._explicit_fault():
            self.reason = "SCAN_UNAVAILABLE"
            self.retired.add(key(msg.operation_id))
            return
        if (
            self.fault_id != NIL
            and not self._permitted()
            and self.fault_operation != msg.operation_id
        ):
            self.reason = "RADAR_FAULT"
            self.retired.add(key(msg.operation_id))
            return
        self.operation = msg.operation_id
        self.requested = msg.translation if msg.translation_valid else msg.rotation
        self._plan()

    def event(self, req: OperatorEvent.Request) -> tuple[bool, str]:
        if req.session != self.session or self.session.session_id == NIL:
            return False, "SESSION_MISMATCH"
        if req.event_id == NIL or req.requester_id == NIL:
            return False, "BAD_REQUEST"
        fingerprint = serialize_message(req)
        previous = self.events.get(key(req.event_id))
        if previous:
            return (
                (previous[1], previous[2])
                if previous[0] == fingerprint
                else (False, "ID_CONFLICT")
            )
        code = self._event(req)
        self.events[key(req.event_id)] = fingerprint, code == "OK", code
        return code == "OK", code

    def _event(self, req: OperatorEvent.Request) -> str:
        if req.kind == OperatorEvent.Request.STOP_OPERATION:
            if self.operation != NIL and req.operation_id != self.operation:
                return "STALE_OPERATION"
            # The neutral snapshot or a protective stop may have arrived first.
            # Fence the cancelled operation, including movement still in transit.
            if req.operation_id != NIL:
                self.retired.add(key(req.operation_id))
            ident = uuid.UUID(bytes=key(req.event_id))
            stop_id = uuid.uuid5(
                uuid.NAMESPACE_URL, "urn:dogzilla:operator-stop:" + str(ident)
            )
            self._stop(
                "RELEASED",
                UUID(uuid=list(stop_id.bytes)),
                revoked_operation=req.operation_id,
            )
            self._retire()
            return "OK"
        if req.requester_id != self.session.owner_id:
            return "NOT_OWNER"
        if req.operation_id != NIL and req.operation_id != self.operation:
            return "STALE_OPERATION"
        if self._deadline(MotionChallenge.CONFIRMATION, req.lease) <= self.now():
            return "EXPIRED"
        if req.alert_id == NIL:
            return "BAD_REQUEST"
        if (
            req.kind == OperatorEvent.Request.ACK_REAR
            and req.alert_id == self.rear_pending
        ):
            self.rear_pending = NIL
        elif (
            req.kind == OperatorEvent.Request.CONFIRM_RADAR
            and self._explicit_fault()
            and req.alert_id == self.health_msg.fault_id
            and req.alert_id == self.fault_id
            and req.human_authorization_id != NIL
        ):
            if not self._permitted():
                self.permission = req.event_id
                self.permission_class = self.fault_class
                self.permission_until = self.now() + self.cfg.radar_permission_ms * MS
        else:
            return "BAD_REQUEST"
        if self.active:
            self._stop("RELEASED")
        self._retire()
        return "OK"

    def command_challenge(self, msg: MotionChallenge) -> None:
        if (
            msg.session != self.session
            or msg.purpose != MotionChallenge.COMMAND
            or msg.token == NIL
            or not self.status().ready
            or self.operation == NIL
            or self.now() >= self.input_until
        ):
            return
        self.command_tokens = {
            k: v for k, v in self.command_tokens.items() if v > self.now()
        }
        if key(msg.token) in self.command_tokens:
            return
        self.command_tokens[key(msg.token)] = self.now() + msg.window_ns
        profile = self._plan()
        if profile is None or self.now() < self.settle_until:
            return
        if not self.active:
            self.started = self.now()
            duration = profile.max_segment_ns
            if profile.target.kind == T.TREAD:
                duration = min(duration, self.cfg.tread_max_duration_ms * MS)
            self.segment_limit = self.started + duration
        decision_until = self.paired_until
        if self.fault_id != NIL:
            decision_until = (
                min(self.permission_until, self.health_until)
                if self._permitted()
                else self.last_good_until
            )
        deadline = min(
            self.input_until, self.segment_limit, self.cap_until, decision_until
        )
        life = min(deadline - self.now(), msg.window_ns) - self.cfg.clock_margin_ms * MS
        if life <= 0:
            return
        self.sequence += 1
        cmd = MotionCommand(
            session=self.session,
            sequence=self.sequence,
            command_id=new_id(),
            operation_id=self.operation,
            segment_id=self.active.segment_id if self.active else new_id(),
            capability_revision=self.cap.revision,
            target=profile.target,
            reason=self.reason,
            lease=MotionLease(token=msg.token, remaining_ns=life),
        )
        self.active = cmd
        self.active_mask = profile.axis_mask
        self.last_command_id = cmd.command_id
        self.last_receipt_id, self.last_receipt_stage = NIL, 0
        self.send(cmd)
