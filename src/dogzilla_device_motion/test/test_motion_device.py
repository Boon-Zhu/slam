import hashlib
import json
import os
import runpy
import select
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest
import rclpy
from rclpy.executors import SingleThreadedExecutor
from rclpy.node import Node
from rclpy.parameter import Parameter
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from unique_identifier_msgs.msg import UUID

from dogzilla_capture_interfaces.msg import CaptureEvent, Feedback
from dogzilla_interfaces.msg import (
    MotionCapabilities,
    MotionChallenge,
    MotionCommand,
    MotionReceipt,
    MotionSession,
    MotionTarget,
)
from dogzilla_interfaces.srv import BindMotionSession


def new_id():
    return UUID(uuid=list(uuid.uuid4().bytes))


class Peer:
    def __init__(self, node, executor):
        self.node = node
        self.executor = executor
        self.caps = []
        self.challenges = []
        self.receipts = []
        self.events = []
        self.feedback = []
        node.create_subscription(
            CaptureEvent, "/capture/device/events", self.events.append, 100
        )
        node.create_subscription(
            Feedback, "/capture/device/feedback", self.feedback.append, 100
        )
        latest = QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT)
        node.create_subscription(
            MotionCapabilities,
            "capabilities",
            self.caps.append,
            QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL),
        )
        node.create_subscription(
            MotionChallenge, "command_challenge", self.challenges.append, latest
        )
        node.create_subscription(MotionReceipt, "receipt", self.receipts.append, 32)
        self.bind = node.create_client(BindMotionSession, "bind_device")
        self.move = node.create_publisher(MotionCommand, "command", latest)
        self.stop = node.create_publisher(MotionCommand, "stop", 10)

    def wait(self, cond):
        limit = time.monotonic() + 4
        while time.monotonic() < limit:
            if result := cond():
                return result
            self.executor.spin_once(timeout_sec=0.01)
        pytest.fail("timeout waiting for protocol event")

    def acquire(self):
        caps = self.wait(lambda: self.caps and self.caps[-1])
        self.session = MotionSession(
            version=1,
            session_id=new_id(),
            operator_epoch=new_id(),
            protection_epoch=new_id(),
            device_epoch=caps.device_epoch,
            owner_id=new_id(),
        )
        req = BindMotionSession.Request(
            session=self.session,
            request_id=new_id(),
            expected_bind_token=caps.bind_token,
        )
        assert self.bind.wait_for_service(timeout_sec=3)
        for _ in range(2):
            op = self.bind.call_async(req)
            self.wait(op.done)
            assert op.result().accepted
        return caps


@pytest.fixture
def peer(request):
    from dogzilla_device_motion.backend import open_writer

    fixture_value = getattr(request, "param", {})
    overrides = fixture_value if isinstance(fixture_value, dict) else {}
    factory = open_writer if isinstance(fixture_value, dict) else fixture_value
    with motion_peer(overrides, factory) as client:
        yield client


@contextmanager
def motion_peer(overrides, factory):
    from dogzilla_device_motion.node import MotionDevice

    rclpy.init()
    namespace = "/motion_test_" + uuid.uuid4().hex
    node = MotionDevice(
        writer_factory=factory,
        namespace=namespace,
        parameter_overrides=[
            Parameter(k, value=v)
            for k, v in {
                "backend": "mock",
                "challenge_period_ms": 20,
                "challenge_window_ms": 500,
                "peer_timeout_ms": 700,
                "clock_margin_ms": 2,
                "max_segment_ms": 900,
                "ready_profiles": "forward_low,forward_left_low,tread_low",
                **overrides,
            }.items()
        ],
    )
    probe = Node("synthetic_protection", namespace=namespace)
    executor = SingleThreadedExecutor()
    executor.add_node(node)
    executor.add_node(probe)
    try:
        yield Peer(probe, executor)
    finally:
        node.destroy_node()
        probe.destroy_node()
        executor.shutdown()
        rclpy.shutdown()


def test_capabilities_and_idempotent_binding(peer):
    caps = peer.acquire()
    assert caps.exclusive_control and caps.recovery_required and caps.version == 1
    assert {p.target.profile for p in caps.profiles if p.availability == p.READY} == {
        "forward_low",
        "forward_left_low",
        "tread_low",
    }
    challenge = peer.wait(lambda: peer.challenges and peer.challenges[-1])
    assert challenge.session == peer.session and challenge.purpose == challenge.COMMAND
    assert challenge.window_ns == 500_000_000 and any(challenge.token.uuid)
    peer.wait(lambda: peer.caps[-1].bind_token != caps.bind_token)


def stop_all(peer, seq, **fields):
    return MotionCommand(
        session=peer.session,
        sequence=seq,
        stop_through_sequence=seq,
        command_id=new_id(),
        target=MotionTarget(kind=MotionTarget.STOP_ALL),
        **fields,
    )


def await_stage(peer, cmd, stage):
    return peer.wait(
        lambda: next(
            (
                r
                for r in reversed(peer.receipts)
                if r.command_id == cmd.command_id and r.stage == stage
            ),
            None,
        )
    )


def move_command(peer, seq, name="forward_low", **fields):
    token = peer.wait(
        lambda: next(
            (c.token for c in reversed(peer.challenges) if c.session == peer.session),
            None,
        )
    )
    cmd = MotionCommand(
        session=peer.session,
        sequence=seq,
        command_id=new_id(),
        operation_id=fields.pop("operation_id", new_id()),
        segment_id=fields.pop("segment_id", new_id()),
        capability_revision=peer.caps[-1].revision,
        target=MotionTarget(
            kind=MotionTarget.TRANSLATE, representation=MotionTarget.NAMED, profile=name
        ),
        **fields,
    )
    cmd.lease.token = token
    cmd.lease.remaining_ns = 450_000_000
    return cmd


def test_stop_barrier_execution_and_refresh(peer):
    peer.acquire()
    cmd = stop_all(peer, 1)
    peer.stop.publish(cmd)
    stopped = await_stage(peer, cmd, MotionReceipt.WRITTEN)
    assert [w.axis for w in stopped.writes] == [1, 2, 4, 8]
    assert all(
        w.expected_bytes == w.written_bytes == 9 and w.outcome == w.COMPLETE
        for w in stopped.writes
    )
    assert (
        stopped.stop_scope == MotionTarget.STOP_ALL
        and stopped.stop_through_sequence == 1
    )
    peer.wait(lambda: not peer.caps[-1].recovery_required)
    move = move_command(peer, 2, "forward_left_low")
    peer.move.publish(move)
    done = await_stage(peer, move, MotionReceipt.WRITTEN)
    assert [w.axis for w in done.writes] == [1, 2]
    assert [r.stage for r in peer.receipts if r.command_id == move.command_id] == [
        1,
        2,
        3,
        4,
    ]
    peer.wait(lambda: peer.challenges[-1].token != move.lease.token)
    refresh = move_command(
        peer,
        3,
        "forward_left_low",
        operation_id=move.operation_id,
        segment_id=move.segment_id,
    )
    peer.move.publish(refresh)
    accepted = await_stage(peer, refresh, MotionReceipt.ACCEPTED)
    assert not accepted.writes
    end = stop_all(
        peer,
        4,
        operation_id=move.operation_id,
        stopped_segment_id=move.segment_id,
        stopped_command_id=refresh.command_id,
        stopped_kind=MotionTarget.TRANSLATE,
    )
    peer.stop.publish(end)
    result = await_stage(peer, end, MotionReceipt.WRITTEN)
    assert result.stopped_command_id == refresh.command_id
    peer.stop.publish(end)
    peer.wait(lambda: sum(r.event_id == result.event_id for r in peer.receipts) == 2)


@pytest.mark.parametrize("peer", [{"peer_timeout_ms": 80}], indirect=True)
def test_watchdog_retires_session_before_recovery(peer):
    caps = peer.acquire()
    initial = stop_all(peer, 1)
    peer.stop.publish(initial)
    await_stage(peer, initial, MotionReceipt.WRITTEN)
    move = move_command(peer, 2)
    peer.move.publish(move)
    await_stage(peer, move, MotionReceipt.WRITTEN)
    local = peer.wait(
        lambda: next(
            (r for r in peer.receipts if r.device_initiated and r.stage == r.WRITTEN),
            None,
        )
    )
    sent = await_stage(peer, move, MotionReceipt.WRITTEN)
    assert 0 < local.end_ns - sent.begin_ns < move.lease.remaining_ns
    assert local.command_sequence == 0 and local.command_id != move.command_id
    assert (
        local.stopped_segment_id == move.segment_id
        and local.stopped_command_id == move.command_id
    )
    assert local.stop_through_sequence == 2 and [w.axis for w in local.writes] == [
        1,
        2,
        4,
        8,
    ]
    peer.wait(
        lambda: (
            peer.caps[-1].recovery_required
            and peer.caps[-1].bind_token != caps.bind_token
        )
    )
    old_session = peer.session
    req = BindMotionSession.Request(
        session=old_session,
        request_id=new_id(),
        expected_bind_token=peer.caps[-1].bind_token,
    )
    retry = peer.bind.call_async(req)
    peer.wait(retry.done)
    assert not retry.result().accepted
    peer.acquire()
    peer.move.publish(move)
    assert await_stage(peer, move, MotionReceipt.REJECTED).reason == "SESSION_MISMATCH"
    locked = move_command(peer, 1)
    peer.move.publish(locked)
    assert (
        await_stage(peer, locked, MotionReceipt.REJECTED).reason == "RECOVERY_REQUIRED"
    )
    recovered = stop_all(peer, 2)
    peer.stop.publish(recovered)
    assert await_stage(peer, recovered, MotionReceipt.WRITTEN).session != old_session


class SyntheticPort:
    def __init__(self, outcome):
        self.outcome = outcome
        self.nonzero = []

    def close(self):
        pass

    def write(self, frame):
        if frame[5] and frame[4] == 0x30:
            self.nonzero.append(frame)
            if self.outcome == "unknown":
                return None
            if self.outcome == "failed":
                raise OSError("synthetic")
            return 3
        return len(frame)


class SyntheticVendor:
    def __init__(self, port):
        self.ser = port

    def _send(self, register, value):
        self.ser.write(bytes([85, 0, 9, 1, register, value, 0, 0, 170]))

    def move_x(self, value):
        self._send(0x30, value)

    def move_y(self, value):
        self._send(0x31, value)

    def mark_time(self, value):
        self._send(0x3C, value)

    def turn(self, value):
        self._send(0x32, value)


def with_uart(outcome):
    from dogzilla_device_capture.vendor_adapter import VendorAdapter
    from dogzilla_device_motion.backend import VendorWriter

    return lambda backend: VendorWriter(
        VendorAdapter(SyntheticVendor(SyntheticPort(outcome)))
    )


@pytest.mark.parametrize(
    ("peer", "outcome", "count", "stage"),
    [
        (with_uart("short"), 2, 3, MotionReceipt.FAILED),
        (with_uart("unknown"), 4, -1, MotionReceipt.UNKNOWN),
        (with_uart("failed"), 3, -1, MotionReceipt.FAILED),
    ],
    indirect=["peer"],
)
def test_failed_axis_blocks_next_nonzero_and_requires_new_stop(
    peer, outcome, count, stage
):
    peer.acquire()
    barrier = stop_all(peer, 1)
    peer.stop.publish(barrier)
    await_stage(peer, barrier, MotionReceipt.WRITTEN)
    move = move_command(peer, 2, "forward_left_low")
    peer.move.publish(move)
    failed = await_stage(peer, move, stage)
    identifier = str(uuid.UUID(bytes=bytes(move.command_id.uuid)))
    event = peer.wait(
        lambda: next(
            (
                e
                for e in peer.events
                if e.kind == "AXIS_WRITE" and e.request_id == identifier
            ),
            None,
        )
    )
    assert event.session_id == str(uuid.UUID(bytes=bytes(peer.session.session_id.uuid)))
    assert json.loads(event.detail)["written_bytes"] == count
    assert event.chunks[0].op == "write_request" and bytes(
        event.chunks[0].data
    ) == bytes.fromhex("55 00 09 01 30 02 00 00 aa")
    if count == 3:
        assert event.chunks[1].op == "write" and bytes(
            event.chunks[1].data
        ) == bytes.fromhex("55 00 09")
    elif stage == MotionReceipt.FAILED:
        assert event.chunks[1].op == "write_failed_unknown_count"
    else:
        assert len(event.chunks) == 1
    assert [
        (w.axis, w.outcome, w.expected_bytes, w.written_bytes) for w in failed.writes
    ] == [(1, outcome, 9, count), (2, 0, 9, -1)]
    emergency = peer.wait(
        lambda: next(
            (r for r in peer.receipts if r.device_initiated and r.stage == r.WRITTEN),
            None,
        )
    )
    assert (
        emergency.command_id != move.command_id
        and emergency.stopped_command_id == move.command_id
    )
    assert [w.axis for w in emergency.writes] == [1, 2, 4, 8]
    peer.move.publish(move)
    assert await_stage(peer, move, MotionReceipt.REJECTED).reason == "SESSION_MISMATCH"


def test_expired_lease_locks_binding_and_late_stop_cannot_retire_new_operation(peer):
    peer.acquire()
    barrier = stop_all(peer, 1)
    peer.stop.publish(barrier)
    await_stage(peer, barrier, MotionReceipt.WRITTEN)
    first = move_command(peer, 2)
    peer.move.publish(first)
    await_stage(peer, first, MotionReceipt.WRITTEN)
    released = stop_all(
        peer,
        3,
        reason="RELEASED",
        operation_id=first.operation_id,
        stopped_segment_id=first.segment_id,
        stopped_command_id=first.command_id,
        stopped_kind=first.target.kind,
    )
    peer.stop.publish(released)
    await_stage(peer, released, MotionReceipt.WRITTEN)
    late = move_command(
        peer, 4, segment_id=first.segment_id, operation_id=first.operation_id
    )
    peer.move.publish(late)
    assert await_stage(peer, late, MotionReceipt.REJECTED).reason == "STALE_OPERATION"
    peer.wait(lambda: peer.challenges[-1].token != first.lease.token)
    current = move_command(peer, 5)
    peer.move.publish(current)
    await_stage(peer, current, MotionReceipt.WRITTEN)
    obsolete = stop_all(
        peer, 6, operation_id=first.operation_id, stopped_segment_id=first.segment_id
    )
    peer.stop.publish(obsolete)
    assert (
        await_stage(peer, obsolete, MotionReceipt.REJECTED).reason == "STALE_OPERATION"
    )
    peer.wait(lambda: peer.challenges[-1].token != current.lease.token)
    expired = move_command(
        peer, 7, operation_id=current.operation_id, segment_id=current.segment_id
    )
    expired.lease.remaining_ns = 1
    peer.move.publish(expired)
    assert await_stage(peer, expired, MotionReceipt.REJECTED).reason == "EXPIRED"
    stopped = peer.wait(
        lambda: next(
            (r for r in peer.receipts if r.device_initiated and r.stage == r.WRITTEN),
            None,
        )
    )
    assert (
        stopped.stopped_command_id == current.command_id and stopped.reason == "EXPIRED"
    )


def test_unmatched_earlier_stop_does_not_unlock_recovery(peer):
    peer.acquire()
    before = move_command(peer, 1)
    peer.move.publish(before)
    assert (
        await_stage(peer, before, MotionReceipt.REJECTED).reason == "RECOVERY_REQUIRED"
    )
    stop = stop_all(peer, 2)
    peer.stop.publish(stop)
    await_stage(peer, stop, MotionReceipt.WRITTEN)
    replay = move_command(peer, 1)
    peer.move.publish(replay)
    assert await_stage(peer, replay, MotionReceipt.REJECTED).reason == "STALE_SEQUENCE"


def test_unconfigured_backend_cannot_advertise_ready():
    from dogzilla_device_motion.node import MotionDevice

    rclpy.init()
    namespace = "/motion_test_" + uuid.uuid4().hex
    node = MotionDevice(namespace=namespace)
    probe = Node("synthetic_read_only", namespace=namespace)
    executor = SingleThreadedExecutor()
    executor.add_node(node)
    executor.add_node(probe)
    try:
        peer = Peer(probe, executor)
        caps = peer.wait(lambda: peer.caps and peer.caps[-1])
        assert (
            not caps.exclusive_control
            and caps.recovery_required
            and caps.reason == "CAPABILITY_UNVERIFIED"
        )
        assert all(p.availability != p.READY for p in caps.profiles)
    finally:
        node.destroy_node()
        probe.destroy_node()
        executor.shutdown()
        rclpy.shutdown()


def slow_uart(backend):
    from dogzilla_device_capture.vendor_adapter import VendorAdapter
    from dogzilla_device_motion.backend import VendorWriter

    class SlowPort(SyntheticPort):
        def write(self, frame):
            if frame[5] and frame[4] == 0x30:
                time.sleep(0.10)
            return len(frame)

    return VendorWriter(VendorAdapter(SyntheticVendor(SlowPort("ok"))))


@pytest.mark.parametrize("peer", [slow_uart], indirect=True)
def test_duplicate_stop_during_two_axis_move_has_no_new_effect(peer):
    peer.acquire()
    initial = stop_all(peer, 1)
    peer.stop.publish(initial)
    await_stage(peer, initial, MotionReceipt.WRITTEN)
    move = move_command(peer, 2, "forward_left_low")
    peer.move.publish(move)
    await_stage(peer, move, MotionReceipt.ACCEPTED)
    peer.stop.publish(initial)
    assert [w.axis for w in await_stage(peer, move, MotionReceipt.WRITTEN).writes] == [
        1,
        2,
    ]


@pytest.mark.parametrize("peer", [slow_uart], indirect=True)
def test_stop_while_first_axis_is_in_flight_cancels_second_write(peer):
    peer.acquire()
    initial = stop_all(peer, 1)
    peer.stop.publish(initial)
    await_stage(peer, initial, MotionReceipt.WRITTEN)
    move = move_command(peer, 2, "forward_left_low")
    peer.move.publish(move)
    await_stage(peer, move, MotionReceipt.ACCEPTED)
    end = stop_all(
        peer, 3, operation_id=move.operation_id, stopped_segment_id=move.segment_id
    )
    peer.stop.publish(end)
    interrupted = await_stage(peer, move, MotionReceipt.FAILED)
    assert interrupted.writes[1].outcome == interrupted.writes[1].NOT_ATTEMPTED
    assert [w.axis for w in await_stage(peer, end, MotionReceipt.WRITTEN).writes] == [
        1,
        2,
        4,
        8,
    ]


def test_scoped_stop_clears_previous_axes_even_if_last_refresh_was_lost(peer):
    peer.acquire()
    boot = stop_all(peer, 1)
    peer.stop.publish(boot)
    await_stage(peer, boot, MotionReceipt.WRITTEN)
    move = move_command(peer, 2, "forward_left_low")
    peer.move.publish(move)
    await_stage(peer, move, MotionReceipt.WRITTEN)
    end = MotionCommand(
        session=peer.session,
        command_id=new_id(),
        sequence=5,
        stop_through_sequence=5,
        operation_id=move.operation_id,
        stopped_command_id=new_id(),
        stopped_segment_id=move.segment_id,
        stopped_kind=MotionTarget.TRANSLATE,
        target=MotionTarget(kind=MotionTarget.STOP_MOVEMENT),
    )
    peer.stop.publish(end)
    result = await_stage(peer, end, MotionReceipt.WRITTEN)
    assert (
        result.stop_scope == MotionTarget.STOP_MOVEMENT
        and result.stopped_command_id == end.stopped_command_id
    )
    assert [w.axis for w in result.writes] == [1, 2]


@pytest.mark.parametrize("peer", [{"max_segment_ms": 200}], indirect=True)
def test_refresh_cannot_restart_segment_timer(peer):
    peer.acquire()
    boot = stop_all(peer, 1)
    peer.stop.publish(boot)
    await_stage(peer, boot, MotionReceipt.WRITTEN)
    move = move_command(peer, 2)
    peer.move.publish(move)
    written = await_stage(peer, move, MotionReceipt.WRITTEN)
    time.sleep(0.10)
    peer.wait(lambda: peer.challenges[-1].token != move.lease.token)
    refresh = move_command(
        peer, 3, operation_id=move.operation_id, segment_id=move.segment_id
    )
    peer.move.publish(refresh)
    await_stage(peer, refresh, MotionReceipt.ACCEPTED)
    stopped = peer.wait(
        lambda: next(
            (r for r in peer.receipts if r.device_initiated and r.stage == r.WRITTEN),
            None,
        )
    )
    assert (
        stopped.stopped_command_id == refresh.command_id
        and stopped.begin_ns - written.begin_ns < 275_000_000
    )


@pytest.mark.parametrize(
    "peer",
    [
        {
            "radar_max_age_ms": 500,
            "radar_max_invalid_arc_rad": 1.0,
            "radar_period_ms": 30,
        }
    ],
    indirect=True,
)
def test_device_radar_health_follows_scan_and_current_device_epoch(peer):
    import math

    from sensor_msgs.msg import LaserScan

    from dogzilla_interfaces.msg import RadarHealth

    reports = []
    qos = QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT)
    peer.node.create_subscription(RadarHealth, "radar_health", reports.append, qos)
    source = peer.node.create_publisher(LaserScan, "/scan", qos)
    caps = peer.wait(lambda: peer.caps and peer.caps[-1])
    empty = peer.wait(lambda: next((x for x in reports if x.reason == "NO_SCAN"), None))
    assert empty.device_epoch == caps.device_epoch and any(empty.fault_id.uuid)
    scan = LaserScan(
        angle_min=0.0,
        angle_max=7 * math.pi / 4,
        angle_increment=math.pi / 4,
        range_min=0.1,
        range_max=5.0,
        ranges=[1.0] * 8,
    )
    scan.header.frame_id = "laser"
    scan.header.stamp = peer.node.get_clock().now().to_msg()
    source.publish(scan)
    healthy = peer.wait(
        lambda: next((x for x in reports if x.health == x.HEALTHY), None)
    )
    assert healthy.scan_header == scan.header and healthy.valid_rays == 8
    assert not any(healthy.fault_id.uuid) and healthy.sequence > empty.sequence
    stale = peer.wait(
        lambda: next((x for x in reports if x.reason == "STALE_SCAN"), None)
    )
    assert stale.fault_id != empty.fault_id
    assert stale.valid_rays == 8 and stale.max_invalid_arc_rad == 0.0


def test_radar_driver_pid_exit_reports_distinct_fault(request):
    import subprocess

    from dogzilla_interfaces.msg import RadarHealth

    child = subprocess.Popen(["sleep", "100"])
    request.addfinalizer(lambda: child.wait(timeout=3))
    request.addfinalizer(child.terminate)
    settings = {
        "radar_driver_pid": child.pid,
        "radar_max_age_ms": 500,
        "radar_max_invalid_arc_rad": 1.0,
        "radar_period_ms": 25,
    }
    from dogzilla_device_motion.node import MotionDevice

    rclpy.init()
    device = MotionDevice(
        namespace="/driver_lifecycle",
        parameter_overrides=[Parameter(k, value=v) for k, v in settings.items()],
    )
    monitor = Node("observer", namespace="/driver_lifecycle")
    executor = SingleThreadedExecutor()
    executor.add_node(device)
    executor.add_node(monitor)
    reports = []
    monitor.create_subscription(
        RadarHealth,
        "radar_health",
        reports.append,
        QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT),
    )
    try:
        peer = Peer(monitor, executor)
        initial = peer.wait(
            lambda: next((h for h in reports if h.reason == "NO_SCAN"), None)
        )
        child.terminate()
        child.wait()
        ended = peer.wait(
            lambda: next((h for h in reports if h.reason == "DRIVER_EXIT"), None)
        )
        assert ended.device_epoch == initial.device_epoch
        assert ended.health == RadarHealth.FAULT and ended.fault_id != initial.fault_id
    finally:
        executor.shutdown()
        device.destroy_node()
        monitor.destroy_node()
        rclpy.shutdown()


@pytest.mark.parametrize(
    "peer",
    [
        {
            "feedback_methods": "read_motor,read_imu_raw",
            "feedback_period_ms": 12,
            "feedback_budget_ms": 10,
        }
    ],
    indirect=True,
)
def test_configured_owner_samples_selected_feedback_in_bound_session(peer):
    peer.acquire()
    session = str(uuid.UUID(bytes=bytes(peer.session.session_id.uuid)))
    for method in ("read_motor", "read_imu_raw"):
        sample = peer.wait(
            lambda method=method: next(
                (
                    f
                    for f in peer.feedback
                    if f.session_id == session and f.method == method and f.valid
                ),
                None,
            )
        )
        assert sample.mono_start_ns <= sample.chunks[0].mono_ns <= sample.mono_end_ns
        assert sample.sequence > 0 and sample.values and sample.chunks[-1].op == "read"


def test_unconfigured_owner_records_missing_feedback_configuration(peer):
    peer.acquire()
    session = str(uuid.UUID(bytes=bytes(peer.session.session_id.uuid)))
    disabled = peer.wait(
        lambda: next(
            (
                e
                for e in peer.events
                if e.session_id == session and e.kind == "FEEDBACK_DISABLED"
            ),
            None,
        )
    )
    assert set(json.loads(disabled.detail)["missing"]) == {
        "feedback_methods",
        "feedback_period_ms",
        "feedback_budget_ms",
    }
    assert not peer.feedback


@pytest.mark.parametrize("explicit_stop", [True, False], ids=["stop", "watchdog"])
def test_owner_yields_unanswered_pty_query_to_four_axis_stop(explicit_stop):
    from dogzilla_device_capture.vendor_adapter import (
        VENDOR_SOURCE_SHA256,
        VendorAdapter,
    )
    from dogzilla_device_motion.backend import VendorWriter

    source = os.environ.get("DOGZILLA_VENDOR_SOURCE")
    if not source:
        pytest.skip(
            "set DOGZILLA_VENDOR_SOURCE to pinned 3.1.9 for the PTY integration"
        )
    assert hashlib.sha256(Path(source).read_bytes()).hexdigest() == VENDOR_SOURCE_SHA256
    factory = runpy.run_path(source)["DOGZILLA"]
    master, slave = os.openpty()
    halt = threading.Event()
    hold = threading.Event()
    held = threading.Event()
    frames = []

    def mcu():
        wire = bytearray()
        while not halt.is_set():
            if not select.select([master], [], [], 0.01)[0]:
                continue
            wire.extend(os.read(master, 4096))
            while len(wire) >= 9:
                frame = bytes(wire[:9])
                del wire[:9]
                frames.append(frame)
                if frame[3] != 2:
                    continue
                if hold.is_set():
                    held.set()
                else:
                    time.sleep(0.002)
                    os.write(master, bytes.fromhex("55 00 09 12 01 23 c0 00 aa"))

    def open_pty(_):
        return VendorWriter(
            VendorAdapter(factory(port=os.ttyname(slave), baud=115200, verbose=False))
        )

    worker = threading.Thread(target=mcu)
    worker.start()
    try:
        with motion_peer(
            {
                "backend": "vendor",
                "peer_timeout_ms": 220,
                "challenge_period_ms": 700,
                "challenge_window_ms": 1500,
                "feedback_period_ms": 15,
                "feedback_budget_ms": 950,
                "feedback_methods": "read_battery",
            },
            open_pty,
        ) as peer:
            peer.acquire()
            boot = stop_all(peer, 1)
            peer.stop.publish(boot)
            await_stage(peer, boot, MotionReceipt.WRITTEN)
            peer.wait(
                lambda: any(s.valid and list(s.values) == [35.0] for s in peer.feedback)
            )
            move = move_command(peer, 2)
            peer.move.publish(move)
            motion = await_stage(peer, move, MotionReceipt.WRITTEN)
            after_move = len(frames)
            hold.set()
            peer.wait(held.is_set)
            if explicit_stop:
                end = stop_all(peer, 3)
                peer.stop.publish(end)
                stopped = await_stage(peer, end, MotionReceipt.WRITTEN)
            else:
                stopped = peer.wait(
                    lambda: next(
                        (
                            r
                            for r in peer.receipts
                            if r.device_initiated and r.stage == r.WRITTEN
                        ),
                        None,
                    )
                )
                assert stopped.reason == "COMMAND_TIMEOUT"
            sample = peer.wait(
                lambda: next(
                    (
                        s
                        for s in peer.feedback
                        if s.mono_start_ns >= motion.end_ns and s.error == "interrupted"
                    ),
                    None,
                )
            )
            assert sample.mono_end_ns <= stopped.begin_ns and not sample.valid
            assert any(c.op == "write" and c.data[3] == 2 for c in sample.chunks)
            command_id = str(uuid.UUID(bytes=bytes(stopped.command_id.uuid)))

            def stop_events():
                return [e for e in peer.events if e.request_id == command_id]

            peer.wait(lambda: len(stop_events()) == 4)
            events = stop_events()
            sent = [bytes(c.data) for e in events for c in e.chunks if c.op == "write"]
            assert [f[4] for f in sent] == [0x30, 0x31, 0x3C, 0x32]
            peer.wait(
                lambda: any(
                    frames[i : i + 4] == sent
                    for i in range(after_move, len(frames) - 3)
                )
            )
    finally:
        halt.set()
        worker.join()
        os.close(master)
        os.close(slave)


def test_query_backend_error_is_recorded_and_motion_owner_still_accepts_stop():
    from dogzilla_device_motion.backend import MockWriter

    class BrokenQuery(MockWriter):
        def query(self, method, interrupt):
            raise OSError("synthetic query failure")

    with motion_peer(
        {
            "feedback_methods": "read_motor",
            "feedback_period_ms": 10,
            "feedback_budget_ms": 8,
        },
        lambda _: BrokenQuery(),
    ) as peer:
        peer.acquire()
        event = peer.wait(
            lambda: next(
                (
                    e
                    for e in peer.events
                    if e.kind == "FEEDBACK_DISABLED"
                    and "synthetic query failure" in e.detail
                ),
                None,
            )
        )
        assert json.loads(event.detail)["error"].startswith("OSError")
        stop = stop_all(peer, 1)
        peer.stop.publish(stop)
        assert len(await_stage(peer, stop, MotionReceipt.WRITTEN).writes) == 4


def test_backpressured_feedback_never_waits_for_uart_output_space():
    from dogzilla_device_capture.vendor_adapter import (
        VENDOR_SOURCE_SHA256,
        VendorAdapter,
    )
    from dogzilla_device_motion.backend import VendorWriter

    source = os.environ.get("DOGZILLA_VENDOR_SOURCE")
    if not source:
        pytest.skip("set DOGZILLA_VENDOR_SOURCE to pinned 3.1.9 for PTY")
    assert hashlib.sha256(Path(source).read_bytes()).hexdigest() == VENDOR_SOURCE_SHA256
    factory = runpy.run_path(source)["DOGZILLA"]
    master, slave = os.openpty()
    try:
        vendor = factory(port=os.ttyname(slave), baud=115200, verbose=False)
        port = vendor.ser
        writer = VendorWriter(VendorAdapter(vendor))
        try:
            import termios

            termios.tcflow(port.fileno(), termios.TCOOFF)
            for block in (b"z" * 4096, b"z"):
                try:
                    while os.write(port.fileno(), block):
                        pass
                except BlockingIOError:
                    pass
            feedback = writer.query("read_battery", lambda: False)
            assert not feedback.valid
            assert any(c.op == "write" and c.data == b"" for c in feedback.chunks)
            termios.tcflow(port.fileno(), termios.TCOON)
            os.set_blocking(master, False)
            try:
                while os.read(master, 4096):
                    pass
            except BlockingIOError:
                pass
            result, _ = writer.write(1, 0)
            assert result.outcome == result.COMPLETE
            assert port.write_timeout == 0.05 and port.timeout == 0.005
        finally:
            writer.close()
    finally:
        os.close(master)
        os.close(slave)
