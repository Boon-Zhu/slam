"""D snapshots, A capability/scan inputs, outgoing wire commands and status."""

import math
import uuid

import pytest
from dogzilla_motion_protection.clearance import Scan
from dogzilla_motion_protection.protection import Protection, Settings
from unique_identifier_msgs.msg import UUID

from dogzilla_interfaces.msg import (
    AxisWrite,
    MotionCapabilities,
    MotionChallenge,
    MotionLease,
    MotionProfile,
    MotionReceipt,
    MotionSession,
    MotionTarget,
    OperationInput,
    RadarHealth,
)
from dogzilla_interfaces.srv import OperatorEvent


def uid():
    return UUID(uuid=list(uuid.uuid4().bytes))


def target(kind, name):
    return MotionTarget(kind=kind, representation=MotionTarget.NAMED, profile=name)


def test_unconfigured_protection_reports_not_ready():
    core = Protection(Settings(), lambda: 0, lambda _: None)
    assert core.status().bind_token == UUID()
    assert not core.status().ready
    assert core.status().reason == "CONFIGURATION_REQUIRED"


MS = 1_000_000


class Rig:
    def __init__(self):
        self.now = MS
        self.commands = []
        self.cfg = Settings(
            challenge_period_ms=5,
            challenge_window_ms=100,
            peer_timeout_ms=200,
            type_change_pause_ms=50,
            recovery_settle_ms=20,
            radar_permission_ms=90,
            tread_max_duration_ms=30,
            scan_max_age_ms=100,
            radar_recovery_ms=10,
            clock_margin_ms=1,
            rear_stop_m=0.25,
            rear_resume_m=0.35,
            turn_stop_m=0.5,
            turn_resume_m=0.6,
            translation_stop_m=0.65,
            tread_envelope_m=0.15,
            tread_drift_m=0.08,
            max_ray_gap_rad=0.03,
        )
        self.c = Protection(self.cfg, lambda: self.now, self.commands.append)
        self.a = MotionCapabilities(
            version=1,
            device_epoch=uid(),
            revision=1,
            bind_token=uid(),
            body_frame="base_link",
            exclusive_control=True,
        )
        self.forward = target(MotionTarget.TRANSLATE, "forward_low")
        self.turn = target(MotionTarget.TURN, "turn_left_low")
        self.tread = target(MotionTarget.TREAD, "tread_low")
        for t, axes in [(self.forward, 1), (self.turn, 8), (self.tread, 4)]:
            self.a.profiles.append(
                MotionProfile(
                    target=t, availability=3, axis_mask=axes, max_segment_ns=400 * MS
                )
            )
        self.c.capabilities(self.a)
        self.session = MotionSession(
            version=1,
            session_id=uid(),
            owner_id=uid(),
            operator_epoch=uid(),
            protection_epoch=self.c.status().session.protection_epoch,
            device_epoch=self.a.device_epoch,
        )
        assert self.c.bind_reason(self.session, self.c.status().bind_token) == "OK"
        self.c.bound(self.session)
        self.seq = 0
        self.health_seq = 0
        self.op = uid()
        self.scan()
        self.input()
        self.ack()
        self.now += 21 * MS
        self.scan()

    def scan(self, changes=(), yaw=0.0):
        self.health_seq += 1
        ranges = [2.0] * 360
        for i, value in changes:
            ranges[i] = value
        stamp = self.health_seq
        self.c.scan(
            Scan(stamp, "laser", -math.pi, math.pi / 180, 0.05, 8.0, ranges, yaw),
            self.now + 100 * MS,
        )
        h = RadarHealth(
            device_epoch=self.a.device_epoch,
            sequence=self.health_seq,
            health=RadarHealth.HEALTHY,
            has_scan=True,
        )
        h.scan_header.stamp.nanosec = stamp
        h.scan_header.frame_id = "laser"
        self.c.health(h)

    def ack(self, axes=(1, 2, 4, 8)):
        stop = self.commands[-1]
        assert stop.target.kind in (MotionTarget.STOP_ALL, MotionTarget.STOP_MOVEMENT)
        receipt = MotionReceipt(
            session=self.session,
            event_id=uid(),
            command_id=stop.command_id,
            command_sequence=stop.sequence,
            stop_scope=stop.target.kind,
            operation_id=stop.operation_id,
            segment_id=stop.segment_id,
            stopped_command_id=stop.stopped_command_id,
            stopped_segment_id=stop.stopped_segment_id,
            stopped_kind=stop.stopped_kind,
            stop_through_sequence=stop.sequence,
            capability_revision=stop.capability_revision,
            stage=MotionReceipt.WRITTEN,
        )
        receipt.writes = [
            AxisWrite(
                axis=a, outcome=AxisWrite.COMPLETE, expected_bytes=4, written_bytes=4
            )
            for a in axes
        ]
        self.c.receipt(receipt)
        return receipt

    def input(self, translation=False, turn=False, holds=()):
        challenge = self.c.challenge(MotionChallenge.INPUT)
        self.seq += 1
        msg = OperationInput(
            session=self.session,
            sequence=self.seq,
            lease=MotionLease(token=challenge.token, remaining_ns=100 * MS),
            translation_valid=translation,
            rotation_valid=turn,
            external_holds=list(holds),
        )
        if translation or turn:
            msg.operation_id = self.op
            msg.observation_mode = OperationInput.DIRECT_HUMAN
        if translation:
            msg.translation = self.forward
        if turn:
            msg.rotation = self.turn
        self.c.input(msg)
        return msg

    def command(self):
        self.c.command_challenge(
            MotionChallenge(
                session=self.session, token=uid(), purpose=2, window_ns=100 * MS
            )
        )
        return self.commands[-1]


def test_valid_snapshot_prioritizes_translation_and_refreshes_same_segment():
    rig = Rig()
    assert rig.c.status().ready
    rig.input(True, True)
    first = rig.command()
    assert first.target == rig.forward and first.operation_id == rig.op
    rig.input(True, True)
    refresh = rig.command()
    assert (
        refresh.segment_id == first.segment_id
        and refresh.command_id != first.command_id
    )
    assert refresh.lease.remaining_ns <= 99 * MS


def test_obstacle_selects_tread_only_with_drift_clearance_then_stops_at_limit():
    rig = Rig()
    rig.input(True, True)
    assert rig.command().target == rig.forward
    rig.scan([(180, 0.4)])
    assert rig.commands[-1].target.kind == MotionTarget.STOP_ALL
    rig.ack()
    assert rig.command().target == rig.tread
    rig.now += 31 * MS
    rig.c.tick()
    assert rig.commands[-1].reason == "TREAD_LIMIT"
    rig.ack()
    rig.input(True, True)
    assert rig.command().target.kind == MotionTarget.STOP_ALL

    rig = Rig()
    rig.scan([(180, 0.2)])
    rig.input(True, True)
    assert rig.command().target.kind == MotionTarget.STOP_ALL
    assert rig.c.status().reason == "TREAD_SPACE_UNKNOWN"


def event(rig, kind, alert, human=False):
    challenge = rig.c.challenge(MotionChallenge.CONFIRMATION)
    return OperatorEvent.Request(
        session=rig.session,
        event_id=uid(),
        kind=kind,
        requester_id=rig.session.owner_id,
        alert_id=alert,
        human_authorization_id=uid() if human else UUID(),
        lease=MotionLease(token=challenge.token, remaining_ns=90 * MS),
    )


def fault(rig, fault_id):
    rig.health_seq += 1
    rig.c.health(
        RadarHealth(
            device_epoch=rig.a.device_epoch,
            sequence=rig.health_seq,
            health=RadarHealth.FAULT,
            fault_id=fault_id,
            fault_class="DRIVER_EXIT",
        )
    )


def test_radar_permission_needs_human_new_operation_and_does_not_renew_on_recurrence():
    rig = Rig()
    rig.input(True)
    assert rig.command().target == rig.forward
    fid = uid()
    fault(rig, fid)
    assert rig.commands[-1].target.kind == MotionTarget.STOP_ALL
    rig.ack()
    denied = event(rig, OperatorEvent.Request.CONFIRM_RADAR, fid)
    assert not rig.c.event(denied)[0]
    confirm = event(rig, OperatorEvent.Request.CONFIRM_RADAR, fid, True)
    assert rig.c.event(confirm)[0]
    assert rig.command().target.kind == MotionTarget.STOP_ALL
    rig.input()
    rig.op = uid()
    rig.input(True)
    assert rig.command().target == rig.forward
    rig.now += 20 * MS
    rig.scan()
    rig.now += 11 * MS
    rig.scan()
    fault(rig, uid())
    assert rig.commands[-1].target.kind == MotionTarget.STOP_ALL
    assert rig.c.event(confirm)[0]
    assert rig.c.status().radar_permission_remaining_ns == 59 * MS
    rig.ack()
    rig.input()
    rig.op = uid()
    rig.input(True)
    assert rig.command().target == rig.forward
    rig.now += 60 * MS
    rig.c.tick()
    assert rig.commands[-1].target.kind == MotionTarget.STOP_ALL
    assert rig.c.status().radar_permission_remaining_ns == 0


def test_rear_ack_leaves_external_hold_and_requires_a_new_operation():
    from dogzilla_interfaces.msg import MotionAlert

    rig = Rig()
    rig.input(True)
    rig.command()
    rig.scan([(0, 0.2)])
    alert = rig.c.status().pending_rear_ack
    assert rig.commands[-1].reason == "REAR_TOO_CLOSE"
    assert alert != UUID() and rig.c.status().hide_forward_key
    rig.ack()
    rig.scan()
    assert rig.c.status().pending_rear_ack == alert
    saving = MotionAlert(code="SAVING", alert_id=uid())
    rig.input(holds=[saving])
    assert rig.c.event(event(rig, OperatorEvent.Request.ACK_REAR, alert))[0]
    assert [a.code for a in rig.c.status().alerts] == ["SAVING"]
    rig.input(True)
    assert rig.command().target.kind == MotionTarget.STOP_ALL
    rig.input()
    rig.op = uid()
    rig.input(True)
    assert rig.command().target == rig.forward
    rig.input(True, holds=[saving])
    assert rig.commands[-1].target.kind == MotionTarget.STOP_ALL
    rig.ack()
    rig.input(True)
    assert rig.command().target.kind == MotionTarget.STOP_ALL


def test_turn_waits_after_matched_stop_and_checks_all_rays_with_hysteresis():
    rig = Rig()
    rig.input(True)
    rig.command()
    rig.input(turn=True)
    assert rig.commands[-1].target.kind == MotionTarget.STOP_ALL
    rig.now += 25 * MS
    receipt = rig.ack()
    rig.now += 35 * MS
    rig.c.receipt(receipt)
    assert rig.command().target.kind == MotionTarget.STOP_ALL
    rig.now += 16 * MS
    rig.scan()
    rig.input(turn=True)
    assert rig.command().target == rig.turn
    rig.scan([(90, 0.45)])
    rig.ack()
    assert rig.command().target == rig.tread
    rig.scan([(90, 0.55)])
    assert rig.command().target == rig.tread
    rig.scan([(90, 0.61)])
    rig.ack()
    assert rig.command().target == rig.turn


def test_old_challenges_and_partial_receipt_cannot_restart_after_input_loss():
    rig = Rig()
    past = rig.input(True)
    rig.command()
    rig.now += 101 * MS
    rig.c.tick()
    assert rig.commands[-1].reason == "INPUT_TIMEOUT"
    rig.c.input(past)
    stop = rig.commands[-1]
    fake = MotionReceipt(
        session=rig.session,
        event_id=uid(),
        command_id=stop.command_id,
        command_sequence=stop.sequence,
        stage=MotionReceipt.WRITTEN,
        stop_scope=MotionTarget.STOP_ALL,
        stop_through_sequence=stop.sequence,
    )
    rig.c.receipt(fake)
    assert not rig.c.status().ready
    rig.ack()
    rig.scan()
    rig.input()
    rig.input(True)
    assert rig.command().target.kind == MotionTarget.STOP_ALL


def test_device_watchdog_retires_binding_and_late_input_stays_stopped():
    rig = Rig()
    rig.input(True)
    rig.command()
    rig.c.receipt(
        MotionReceipt(
            session=rig.session,
            event_id=uid(),
            device_initiated=True,
            command_id=uid(),
            stop_scope=MotionTarget.STOP_ALL,
            stage=MotionReceipt.WRITTEN,
            reason="COMMAND_TIMEOUT",
        )
    )
    assert rig.c.status().session.session_id == UUID()
    assert not rig.c.status().ready
    assert rig.c.status().reason == "COMMAND_TIMEOUT"


def test_degraded_command_cannot_outlive_permission_or_use_wrong_confirmation():
    rig = Rig()
    fid = uid()
    fault(rig, fid)
    wrong = event(rig, OperatorEvent.Request.ACK_REAR, fid, True)
    assert not rig.c.event(wrong)[0]
    confirm = event(rig, OperatorEvent.Request.CONFIRM_RADAR, fid, True)
    assert rig.c.event(confirm)[0]
    rig.now += 65 * MS
    rig.input()
    rig.op = uid()
    rig.input(True)
    cmd = rig.command()
    assert cmd.target == rig.forward
    assert 0 < cmd.lease.remaining_ns <= 25 * MS


def test_verified_transition_to_tread_uses_scoped_stop_and_requires_axis_write():
    from dogzilla_interfaces.msg import MotionTransition

    rig = Rig()
    rig.a.transitions.append(
        MotionTransition(previous=rig.forward, following=rig.tread, clear_mask=1)
    )
    rig.c.capabilities(rig.a)
    rig.input(True)
    rig.command()
    rig.scan([(180, 0.4)])
    stop = rig.commands[-1]
    assert (
        stop.target.kind == MotionTarget.STOP_MOVEMENT
        and stop.successor_kind == MotionTarget.TREAD
    )
    receipt = rig.ack()
    assert rig.command().target.kind == MotionTarget.STOP_MOVEMENT
    receipt.event_id = uid()
    receipt.writes = [
        AxisWrite(axis=1, outcome=AxisWrite.COMPLETE, expected_bytes=8, written_bytes=8)
    ]
    rig.c.receipt(receipt)
    assert rig.command().target == rig.tread


def test_direction_uses_scan_transform_and_unknown_rays_never_allow_tread():
    rig = Rig()
    rig.scan([(0, 0.4)], yaw=math.pi)
    rig.input(True)
    assert rig.command().target == rig.tread
    rig.scan([(0, float("nan"))], yaw=math.pi)
    assert rig.commands[-1].target.kind == MotionTarget.STOP_ALL
    assert rig.commands[-1].reason == "TREAD_SPACE_UNKNOWN"
    assert rig.c.status().operation_id == UUID()
    rig.ack()
    rig.scan()
    rig.input(True)
    assert rig.command().target.kind == MotionTarget.STOP_ALL


def test_operator_stop_matches_d_proof_and_does_not_revoke_a_later_operation():
    rig = Rig()
    rig.input(True)
    rig.command()
    stop = OperatorEvent.Request(
        session=rig.session,
        requester_id=uid(),
        event_id=uid(),
        operation_id=rig.op,
        kind=OperatorEvent.Request.STOP_OPERATION,
    )
    assert rig.c.event(stop) == (True, "OK")
    observed = rig.commands[-1]
    expected = uuid.uuid5(
        uuid.NAMESPACE_URL,
        "urn:dogzilla:operator-stop:" + str(uuid.UUID(bytes=bytes(stop.event_id.uuid))),
    )
    assert (
        observed.target.kind == MotionTarget.STOP_ALL
        and bytes(observed.command_id.uuid) == expected.bytes
    )
    rig.ack()
    rig.input()
    rig.op = uid()
    rig.input(True)
    rig.command()
    before = len(rig.commands)
    assert rig.c.event(stop) == (True, "OK")
    stop.event_id = uid()
    assert rig.c.event(stop) == (False, "STALE_OPERATION")
    assert len(rig.commands) == before


def test_operation_pressed_during_initial_stop_cannot_start_after_settling():
    rig = Rig()
    session = MotionSession(
        version=1,
        owner_id=uid(),
        operator_epoch=uid(),
        session_id=uid(),
        protection_epoch=rig.session.protection_epoch,
        device_epoch=rig.a.device_epoch,
    )
    rig.c.bound(session)
    rig.session = session
    rig.input()
    rig.scan()
    rig.now += 12 * MS
    rig.scan()
    rig.input(True)
    rig.ack()
    rig.now += 25 * MS
    rig.scan()
    rig.input(True)
    assert rig.command().target.kind == MotionTarget.STOP_ALL


def test_stop_arriving_before_first_input_fences_that_operation():
    rig = Rig()
    req = OperatorEvent.Request(
        session=rig.session,
        requester_id=rig.session.owner_id,
        event_id=uid(),
        operation_id=rig.op,
        kind=OperatorEvent.Request.STOP_OPERATION,
    )
    assert rig.c.event(req) == (True, "OK")
    stop = rig.commands[-1]
    assert stop.operation_id == req.operation_id
    rig.ack()
    rig.input()
    rig.input(True)
    assert rig.command() == stop


def test_reordered_full_stop_writes_cannot_release_a_motion_barrier():
    rig = Rig()
    rig.input(True)
    rig.command()
    rig.scan([(180, 0.4)])
    rig.ack((2, 1, 4, 8))
    assert not rig.c.status().ready
    assert rig.command().target.kind == MotionTarget.STOP_ALL
    rig.ack()
    assert rig.command().target == rig.tread


@pytest.mark.parametrize("health", ["unpaired", "expired", "unknown", "missing"])
def test_only_a_current_identified_device_fault_can_be_confirmed(health):
    rig = Rig()
    if health == "missing":
        rig.c.bound(rig.session)
    else:
        rig.now += 101 * MS
        if health != "expired":
            rig.c.health(
                RadarHealth(
                    device_epoch=rig.a.device_epoch,
                    sequence=rig.health_seq + 1,
                    health=RadarHealth.HEALTHY
                    if health == "unpaired"
                    else RadarHealth.UNKNOWN,
                )
            )
    rig.c.tick()
    status = rig.c.status()
    for alert in status.alerts:
        assert not rig.c.event(
            event(rig, OperatorEvent.Request.CONFIRM_RADAR, alert.alert_id, True)
        )[0]
    assert all(alert.code != "RADAR_FAULT" for alert in status.alerts)
    assert status.radar_permission_id == UUID()
    rig.input()
    rig.input(True)
    assert rig.command().target.kind == MotionTarget.STOP_ALL


def test_existing_radar_permission_cannot_cover_loss_of_device_health():
    rig = Rig()
    fid = uid()
    fault(rig, fid)
    assert rig.c.event(event(rig, OperatorEvent.Request.CONFIRM_RADAR, fid, True))[0]
    rig.input()
    rig.input(True)
    assert rig.command().target == rig.forward
    rig.health_seq += 1
    rig.c.health(
        RadarHealth(
            device_epoch=rig.a.device_epoch,
            sequence=rig.health_seq,
            health=RadarHealth.UNKNOWN,
        )
    )
    stop = rig.commands[-1]
    assert stop.target.kind == MotionTarget.STOP_ALL
    assert rig.c.status().radar_permission_remaining_ns > 0
    assert not rig.c.event(event(rig, OperatorEvent.Request.CONFIRM_RADAR, fid, True))[
        0
    ]
    rig.ack()
    rig.input()
    rig.op = uid()
    rig.input(True)
    assert rig.command() == stop
