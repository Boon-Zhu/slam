"""Single-owner device-side implementation of motion protocol v1."""

from collections.abc import Callable, Iterable
from time import monotonic_ns
from uuid import uuid4

from dogzilla_device_capture.contracts import SerialChunk
from unique_identifier_msgs.msg import UUID  # type: ignore[import-untyped]

from dogzilla_interfaces.msg import (  # type: ignore[import-untyped]
    AxisWrite as Axis,
)
from dogzilla_interfaces.msg import (
    MotionCapabilities,
    MotionChallenge,
    MotionCommand,
    MotionProfile,
    MotionSession,
)
from dogzilla_interfaces.msg import (
    MotionReceipt as Receipt,
)
from dogzilla_interfaces.msg import (
    MotionTarget as Target,
)
from dogzilla_interfaces.srv import BindMotionSession  # type: ignore[import-untyped]

from .backend import Writer
from .settings import Settings

AXES = (Axis.X, Axis.Y, Axis.MARK_TIME, Axis.TURN)
PROFILES = {
    "forward_low": (Target.TRANSLATE, ((Axis.X, 2),)),
    "backward_low": (Target.TRANSLATE, ((Axis.X, -4),)),
    "left_low": (Target.TRANSLATE, ((Axis.Y, 2),)),
    "right_low": (Target.TRANSLATE, ((Axis.Y, -2),)),
    "forward_left_low": (Target.TRANSLATE, ((Axis.X, 2), (Axis.Y, 2))),
    "turn_left_low": (Target.TURN, ((Axis.TURN, 30),)),
    "turn_right_low": (Target.TURN, ((Axis.TURN, -30),)),
    "tread_low": (Target.TREAD, ((Axis.MARK_TIME, 10),)),
}


def new_id() -> UUID:
    return UUID(uuid=list(uuid4().bytes))


def key(identity: UUID) -> bytes:
    return bytes(identity.uuid)


class Execution:
    def __init__(
        self,
        writer: Writer | None,
        settings: Settings,
        advertise: Callable[[MotionCapabilities], None],
        challenge: Callable[[MotionChallenge], None],
        receipt: Callable[[Receipt], None],
        record_write: Callable[[MotionCommand, Axis, tuple[SerialChunk, ...]], None],
    ) -> None:
        self.writer = writer
        self.record_write = record_write
        self.advertise = advertise
        self.publish_challenge = challenge
        self.publish_receipt = receipt
        self.window = settings.challenge_window_ms * 1_000_000
        self.peer_timeout = settings.peer_timeout_ms * 1_000_000
        self.margin = settings.clock_margin_ms * 1_000_000
        self.max_segment = settings.max_segment_ms * 1_000_000
        self.configured = (
            settings.challenge_period_ms > 0
            and self.margin > 0
            and self.margin < min(self.window, self.peer_timeout, self.max_segment)
        )
        self.session: MotionSession | None = None
        self.challenges: dict[bytes, int] = {}
        self.used_sessions: set[bytes] = set()
        self.bind_result: (
            tuple[BindMotionSession.Request, BindMotionSession.Response] | None
        ) = None
        self.active: MotionCommand | None = None
        self.last_sequence = 0
        self.fence = 0
        self.results: dict[bytes, tuple[MotionCommand, Receipt]] = {}
        self.retired_segments: set[bytes] = set()
        self.retired_operations: set[bytes] = set()
        self.full_stop = False
        self.deadline = 0
        self.segment_deadline = 0
        self.caps = MotionCapabilities(
            version=1,
            device_epoch=new_id(),
            bind_token=new_id(),
            revision=1,
            exclusive_control=writer is not None,
            recovery_required=True,
            reason="RECOVERY_REQUIRED",
            body_frame="base_link",
        )
        if not writer or not self.configured:
            self.caps.reason = "CAPABILITY_UNVERIFIED"
        requested = set(settings.ready_profiles.split(","))
        for name, (kind, plan) in PROFILES.items():
            adopted = name in ("forward_low", "backward_low")
            available = MotionProfile.ADOPTED if adopted else MotionProfile.OBSERVED
            if self.configured and writer and name in requested:
                available = MotionProfile.READY
            self.caps.profiles.append(
                MotionProfile(
                    target=Target(kind=kind, representation=Target.NAMED, profile=name),
                    availability=available,
                    axis_mask=sum(axis for axis, _ in plan),
                    max_segment_ns=max(0, self.max_segment),
                    conditions=settings.backend,
                    evidence_ref="motion-interface-specification §2"
                    if settings.backend == "vendor"
                    else "synthetic",
                )
            )
        self.advertise(self.caps)

    def bind(self, req: BindMotionSession.Request) -> BindMotionSession.Response:
        if self.bind_result and req.request_id == self.bind_result[0].request_id:
            if req == self.bind_result[0]:
                return self.bind_result[1]
            reason = "ID_CONFLICT"
        elif req.session.version != 1:
            reason = "VERSION_MISMATCH"
        elif not all(
            any(x.uuid)
            for x in (
                req.request_id,
                req.session.session_id,
                req.session.owner_id,
                req.session.operator_epoch,
                req.session.protection_epoch,
            )
        ):
            reason = "BAD_REQUEST"
        elif (
            req.expected_bind_token != self.caps.bind_token
            or req.session.device_epoch != self.caps.device_epoch
        ):
            reason = "SESSION_MISMATCH"
        elif key(req.session.session_id) in self.used_sessions:
            reason = "SESSION_MISMATCH"
        elif self.active:
            reason = "RECOVERY_REQUIRED"
        elif not self.writer:
            reason = "CAPABILITY_UNVERIFIED"
        else:
            reason = "OK"
        resp = BindMotionSession.Response(
            accepted=reason == "OK", request_id=req.request_id, reason=reason
        )
        if resp.accepted:
            self.last_sequence = self.fence = 0
            self.full_stop = False
            self.results.clear()
            self.retired_segments.clear()
            self.retired_operations.clear()
            self.used_sessions.add(key(req.session.session_id))
            self.session = req.session
            self.bind_result = (req, resp)
            self.challenges.clear()
            self.caps.bind_token = new_id()
            self.caps.recovery_required = True
            self.caps.reason = "RECOVERY_REQUIRED"
            self.advertise(self.caps)
        return resp

    def heartbeat(self) -> None:
        now = monotonic_ns()
        self.advertise(self.caps)
        if self.session and self.configured:
            self.challenges = {
                k: t for k, t in self.challenges.items() if t + self.window > now
            }
            token = new_id()
            self.challenges[key(token)] = now
            self.publish_challenge(
                MotionChallenge(
                    session=self.session,
                    purpose=MotionChallenge.COMMAND,
                    token=token,
                    window_ns=self.window,
                )
            )

    def emit(
        self,
        cmd: MotionCommand,
        stage: int,
        reason: str,
        writes: Iterable[Axis] = (),
        begin: int = 0,
        local: bool = False,
        remember: bool = True,
    ) -> None:
        stopping = cmd.target.kind in (Target.STOP_ALL, Target.STOP_MOVEMENT)
        receipt = Receipt(
            session=cmd.session,
            event_id=new_id(),
            command_id=cmd.command_id,
            command_sequence=cmd.sequence,
            capability_revision=cmd.capability_revision,
            operation_id=cmd.operation_id,
            segment_id=cmd.segment_id,
            stopped_command_id=cmd.stopped_command_id,
            stopped_segment_id=cmd.stopped_segment_id,
            stopped_kind=cmd.stopped_kind,
            stop_through_sequence=cmd.stop_through_sequence,
            stop_scope=cmd.target.kind if stopping else Target.NONE,
            stage=stage,
            reason=reason,
            writes=list(writes),
            begin_ns=begin,
            end_ns=monotonic_ns(),
            device_initiated=local,
        )
        if remember and not local and self.session and cmd.session == self.session:
            self.results[key(cmd.command_id)] = (cmd, receipt)
        self.publish_receipt(receipt)

    def command(
        self, cmd: MotionCommand, stop_channel: bool, interrupted: Callable[[], bool]
    ) -> None:
        if self.session is None or cmd.session != self.session:
            self.emit(cmd, Receipt.REJECTED, "SESSION_MISMATCH", remember=False)
            return
        saved = self.results.get(key(cmd.command_id))
        if saved:
            if saved[0] == cmd:
                self.publish_receipt(saved[1])
            else:
                self.emit(cmd, Receipt.REJECTED, "ID_CONFLICT", remember=False)
                if self.active:
                    self.emergency("ID_CONFLICT")
            return
        # Retire the entire binding before evicting its replay/retirement records.
        if len(self.results) >= 16_384:
            self.emergency("RECOVERY_REQUIRED")
            self.emit(cmd, Receipt.REJECTED, "RECOVERY_REQUIRED", remember=False)
            return
        self.emit(cmd, Receipt.RECEIVED, cmd.reason)
        is_stop = cmd.target.kind in (Target.STOP_ALL, Target.STOP_MOVEMENT)
        if not any(cmd.command_id.uuid) or not cmd.sequence or stop_channel != is_stop:
            self.reject(cmd, "BAD_REQUEST")
        elif is_stop:
            self.stop(cmd)
        else:
            self.move(cmd, interrupted)

    def reject(self, cmd: MotionCommand, reason: str, halt: bool = True) -> None:
        self.emit(cmd, Receipt.REJECTED, reason)
        if self.active and halt:
            self.emergency(reason)

    def execute(
        self,
        cmd: MotionCommand,
        plan: Iterable[tuple[int, int]],
        interrupted: Callable[[], bool],
        local: bool = False,
    ) -> str:
        assert self.writer is not None
        begin = monotonic_ns()
        self.emit(cmd, Receipt.ACCEPTED, cmd.reason, begin=begin, local=local)
        writes = []
        abort = ""
        for axis, value in plan:
            if value and not abort:
                if monotonic_ns() >= self.deadline:
                    abort = "EXPIRED"
                elif interrupted():
                    abort = "CONTROL_LOST"
            if value and abort:
                writes.append(
                    Axis(
                        axis=axis,
                        outcome=Axis.NOT_ATTEMPTED,
                        expected_bytes=9,
                        written_bytes=-1,
                    )
                )
                continue
            try:
                result, chunks = self.writer.write(axis, value)
            except Exception:
                chunks = ()
                result = Axis(
                    axis=axis, outcome=Axis.FAILED, expected_bytes=9, written_bytes=-1
                )
            self.record_write(cmd, result, chunks)
            writes.append(result)
            if result.outcome != Axis.COMPLETE:
                abort = (
                    "WRITE_UNKNOWN"
                    if result.outcome == Axis.UNKNOWN
                    else "WRITE_FAILED"
                )
        self.emit(cmd, Receipt.CALL_RETURNED, abort or cmd.reason, writes, begin, local)
        stage = Receipt.WRITTEN
        if abort:
            stage = Receipt.UNKNOWN if abort == "WRITE_UNKNOWN" else Receipt.FAILED
        self.emit(cmd, stage, abort or cmd.reason, writes, begin, local)
        return abort

    def move(self, cmd: MotionCommand, interrupted: Callable[[], bool]) -> None:
        if cmd.sequence <= max(self.fence, self.last_sequence):
            return self.reject(cmd, "STALE_SEQUENCE", halt=False)
        if (
            key(cmd.operation_id) in self.retired_operations
            or key(cmd.segment_id) in self.retired_segments
        ):
            return self.reject(cmd, "STALE_OPERATION", halt=False)
        if self.caps.recovery_required or not self.configured:
            return self.reject(cmd, "RECOVERY_REQUIRED")
        if not all(any(i.uuid) for i in (cmd.operation_id, cmd.segment_id)) or (
            cmd.stop_through_sequence
            or any(cmd.stopped_command_id.uuid)
            or any(cmd.stopped_segment_id.uuid)
            or cmd.stopped_kind
            or cmd.successor_kind
        ):
            return self.reject(cmd, "BAD_REQUEST")
        if cmd.capability_revision != self.caps.revision:
            return self.reject(cmd, "CAPABILITY_CHANGED")
        profile = next(
            (
                p
                for p in self.caps.profiles
                if p.target == cmd.target and p.availability == p.READY
            ),
            None,
        )
        if profile is None:
            return self.reject(cmd, "REJECTED_UNEXECUTABLE")
        if self.active and (
            cmd.segment_id != self.active.segment_id
            or cmd.target != self.active.target
            or cmd.operation_id != self.active.operation_id
        ):
            return self.reject(cmd, "RECOVERY_REQUIRED")
        if not self.active and not self.full_stop:
            return self.reject(cmd, "RECOVERY_REQUIRED")
        now = monotonic_ns()
        if self.active and now >= self.deadline:
            return self.reject(cmd, "COMMAND_TIMEOUT")
        issued = self.challenges.pop(key(cmd.lease.token), None)
        if issued is None:
            return self.reject(cmd, "EXPIRED")
        segment_end = (
            self.segment_deadline if self.active else now + profile.max_segment_ns
        )
        deadline = (
            min(
                issued + min(cmd.lease.remaining_ns, self.window),
                now + self.peer_timeout,
                segment_end,
            )
            - self.margin
        )
        if now >= deadline:
            return self.reject(cmd, "EXPIRED")
        self.deadline = deadline
        self.segment_deadline = segment_end
        self.last_sequence = cmd.sequence
        refreshing = self.active is not None
        self.active = cmd
        self.full_stop = False
        if refreshing:
            self.emit(cmd, Receipt.ACCEPTED, cmd.reason)
        else:
            error = self.execute(cmd, PROFILES[cmd.target.profile][1], interrupted)
            if error and error != "CONTROL_LOST":
                self.emergency(error)

    def is_retired_stop(self, cmd: MotionCommand) -> bool:
        if not self.active:
            return False
        if cmd.operation_id != self.active.operation_id and (
            key(cmd.operation_id) in self.retired_operations
            or cmd.sequence < self.active.sequence
        ):
            return True
        return (
            key(cmd.stopped_segment_id) in self.retired_segments
            and cmd.stopped_segment_id != self.active.segment_id
        )

    def stop(self, cmd: MotionCommand) -> None:
        if (
            cmd.stop_through_sequence != cmd.sequence
            or cmd.target != Target(kind=cmd.target.kind)
            or any(cmd.lease.token.uuid)
            or cmd.lease.remaining_ns
            or cmd.stopped_kind
            not in (Target.NONE, Target.TRANSLATE, Target.TURN, Target.TREAD)
            or cmd.successor_kind not in (Target.NONE, Target.TREAD)
            or (
                cmd.target.kind == Target.STOP_ALL and cmd.successor_kind != Target.NONE
            )
        ):
            return self.reject(cmd, "BAD_REQUEST")
        if self.is_retired_stop(cmd):
            return self.reject(cmd, "STALE_OPERATION", halt=False)
        self.fence = max(self.fence, cmd.stop_through_sequence)
        self.last_sequence = max(self.last_sequence, cmd.sequence)
        if cmd.target.kind == Target.STOP_ALL:
            axes = AXES
        elif (
            self.active
            and self.active.segment_id == cmd.stopped_segment_id
            and self.active.target.kind == cmd.stopped_kind
        ):
            axes = tuple(a for a, v in PROFILES[self.active.target.profile][1])
        else:
            return self.reject(cmd, "RECOVERY_REQUIRED")
        error = self.execute(cmd, [(a, 0) for a in axes], lambda: False)
        if error:
            self.emergency(error)
            return
        if self.active:
            self.retired_segments.add(key(self.active.segment_id))
        if any(cmd.stopped_segment_id.uuid):
            self.retired_segments.add(key(cmd.stopped_segment_id))
        if cmd.reason in ("RELEASED", "INPUT_TIMEOUT", "CONTROL_LOST") and any(
            cmd.operation_id.uuid
        ):
            self.retired_operations.add(key(cmd.operation_id))
        self.active = None
        self.deadline = 0
        self.full_stop = cmd.target.kind == Target.STOP_ALL
        if self.full_stop:
            self.caps.recovery_required = False
            self.caps.fault_level = 0
            self.caps.reason = "OK" if self.configured else "CAPABILITY_UNVERIFIED"
            self.advertise(self.caps)

    def emergency(self, reason: str) -> None:
        if not self.session:
            return
        active = self.active
        cmd = MotionCommand(
            session=self.session,
            command_id=new_id(),
            capability_revision=self.caps.revision,
            stop_through_sequence=self.last_sequence,
            target=Target(kind=Target.STOP_ALL),
            reason=reason,
        )
        if active:
            cmd.operation_id = active.operation_id
            cmd.stopped_segment_id = active.segment_id
            cmd.stopped_command_id = active.command_id
            cmd.stopped_kind = active.target.kind
        self.emit(cmd, Receipt.RECEIVED, reason, local=True)
        error = self.execute(cmd, [(a, 0) for a in AXES], lambda: False, local=True)
        self.session = self.active = None
        self.challenges.clear()
        self.bind_result = None
        self.deadline = 0
        self.full_stop = False
        self.caps.bind_token = new_id()
        self.caps.recovery_required = True
        self.caps.reason = error or reason
        self.caps.fault_level = 3 if error else 2
        self.advertise(self.caps)
