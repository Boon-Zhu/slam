"""ROS wire acceptance with simulated C/A and a real D client session."""

from threading import Thread
from time import monotonic, monotonic_ns, sleep
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import pytest


def eventually(fn):
    end = monotonic() + 5
    while monotonic() < end:
        result = fn()
        if result:
            return result
        sleep(0.01)
    raise AssertionError("ROS condition timeout")


def test_bound_cli_input_and_confirmed_stop_cross_generated_ros_interfaces(
    monkeypatch, tmp_path
):
    rclpy = pytest.importorskip("rclpy")
    from dogzilla_interfaces.msg import (
        AxisWrite,
        MotionCapabilities,
        MotionChallenge,
        MotionCommand,
        MotionReceipt,
        MotionStatus,
        OperationInput,
    )
    from dogzilla_interfaces.srv import BindMotionSession, OperatorEvent
    from dogzilla_operator.ros_link import RosProtection
    from dogzilla_operator.session import OperatorSession
    from rclpy.executors import SingleThreadedExecutor
    from unique_identifier_msgs.msg import UUID as RosUUID

    def uid(value=None):
        return RosUUID(uuid=list((value or uuid4()).bytes))

    monkeypatch.setenv("ROS_LOG_DIR", str(tmp_path))
    rclpy.init(args=[])
    ns = "/fixture_" + uuid4().hex
    peer = rclpy.create_node("protection_fixture", namespace=ns)
    node = rclpy.create_node("operator_fixture", namespace=ns)
    link = RosProtection(node, 1000, 200)
    session = OperatorSession(link, monotonic_ns, 500, 500, 1, cli_max_duration_ms=1000)
    link.attach(session)
    executor = SingleThreadedExecutor()
    executor.add_node(node)
    executor.add_node(peer)
    capabilities = MotionCapabilities(
        version=1, device_epoch=uid(), bind_token=uid(), revision=1
    )
    status = MotionStatus(bind_token=uid())
    status.session.version = 1
    status.session.protection_epoch = uid()
    cap = peer.create_publisher(MotionCapabilities, "motion/capabilities", link.latched)
    health = peer.create_publisher(MotionStatus, "motion/status", link.latched)
    challenge = peer.create_publisher(
        MotionChallenge, "motion/input_challenge", link.latest
    )
    commands = peer.create_publisher(MotionCommand, "motion/command", link.latest)
    stops = peer.create_publisher(MotionCommand, "motion/stop", 10)
    receipts = peer.create_publisher(MotionReceipt, "motion/receipt", 32)
    observed = []

    def publish():
        status.sequence += 1
        health.publish(status)
        cap.publish(capabilities)
        challenge.publish(
            MotionChallenge(
                session=status.session, purpose=1, token=uid(), window_ns=500000000
            )
        )

    def bind(req, res):
        status.session = req.session
        res.accepted = True
        res.request_id = req.request_id
        return res

    def consume(msg):
        if msg.session == status.session:
            if not msg.translation_valid and not msg.rotation_valid:
                status.ready = True
            else:
                observed.append(msg)

    def stop(req, res):
        event_id = UUID(bytes=bytes(req.event_id.uuid))
        key = uid(uuid5(NAMESPACE_URL, "urn:dogzilla:operator-stop:" + str(event_id)))
        cmd = MotionCommand(
            session=req.session,
            command_id=key,
            sequence=19,
            capability_revision=1,
            operation_id=req.operation_id,
            stop_through_sequence=19,
        )
        cmd.target.kind = 5
        stops.publish(cmd)
        receipt = MotionReceipt(
            session=req.session,
            command_id=key,
            event_id=uid(),
            capability_revision=1,
            operation_id=req.operation_id,
            command_sequence=19,
            stop_through_sequence=19,
            stop_scope=5,
            stage=4,
            writes=[
                AxisWrite(axis=i, outcome=1, expected_bytes=9, written_bytes=9)
                for i in (1, 2, 4, 8)
            ],
        )
        receipts.publish(receipt)
        res.accepted = True
        res.event_id = req.event_id
        return res

    peer.create_timer(0.03, publish)
    peer.create_subscription(OperationInput, "motion/input", consume, link.latest)
    peer.create_service(BindMotionSession, "motion/bind_control", bind)
    peer.create_service(OperatorEvent, "motion/operator_event", stop)
    node.create_timer(0.02, link.service_tick)
    worker = Thread(target=executor.spin)
    worker.start()
    try:
        cli = session.call("connect", "", {"interface": "cli"})["token"]
        eventually(lambda: session.call("claim", cli, {})["ok"])
        eventually(lambda: session.call("status", cli, {})["ready"])

        def send(target):
            token = session.call("challenge", cli, {})["challenge"]
            return session.call(
                "input",
                cli,
                {
                    "challenge": token,
                    "translation": target,
                    "duration_ms": 400,
                    "remaining_ms": 400,
                },
            )

        assert send("")["ok"] and send("forward_low")["ok"]
        msg = eventually(lambda: observed and observed[-1])
        assert msg.translation.profile == "forward_low" and msg.lease.remaining_ns > 0
        # Each C status nominates the actual command and receipt in this session.
        first = MotionCommand(session=status.session, sequence=10, command_id=uid())
        following = MotionCommand(session=status.session, sequence=11, command_id=uid())
        older = MotionReceipt(
            session=status.session,
            command_id=first.command_id,
            command_sequence=10,
            event_id=uid(),
            stage=MotionReceipt.WRITTEN,
        )
        written = MotionReceipt(
            session=status.session,
            command_id=following.command_id,
            command_sequence=11,
            event_id=uid(),
            stage=MotionReceipt.WRITTEN,
        )
        status.last_command_id = following.command_id
        status.last_receipt_event_id = older.event_id
        commands.publish(following)
        receipts.publish(older)

        def read():
            return session.call("status", cli, {})

        eventually(lambda: read()["command"].get("sequence") == 11)
        assert read()["receipt_pending"] and not read()["receipt"]
        status.last_receipt_event_id = written.event_id
        receipts.publish(written)
        eventually(lambda: read()["receipt"].get("stage") == MotionReceipt.WRITTEN)
        from copy import deepcopy

        late = deepcopy(written)
        late.event_id, late.stage = uid(), MotionReceipt.RECEIVED
        receipts.publish(late)
        # Marker arrives on the same ordered receipt stream after the late event.
        marker = MotionReceipt(
            session=status.session,
            event_id=uid(),
            command_id=uid(),
            device_initiated=True,
            stop_scope=5,
            stage=MotionReceipt.WRITTEN,
        )
        receipts.publish(marker)
        eventually(lambda: read()["device_stop"].get("stop_scope") == 5)
        assert read()["receipt"]["stage"] == MotionReceipt.WRITTEN
        assert not read()["receipt_pending"]
        # A nominated newer receipt is still in transit.
        status.last_receipt_event_id = uid()
        assert eventually(lambda: read()["receipt_pending"] and not read()["receipt"])
        key = session.call("stop", cli, {})["stop"]["command_id"]
        eventually(lambda: session.call("status", cli, {})["stop"]["written"])
        assert session.call("settled", cli, {"command_id": key})["ok"]
    finally:
        executor.shutdown()
        worker.join(timeout=5)
        peer.destroy_node()
        node.destroy_node()
        rclpy.shutdown()


def test_operator_watchdog_runs_when_ros_simulation_time_is_paused():
    rclpy = pytest.importorskip("rclpy")
    from dogzilla_operator.node import install_timers
    from dogzilla_operator.session import OperatorSession
    from dogzilla_operator.simulation import SimulatedProtection
    from rclpy.parameter import Parameter

    rclpy.init(args=[])
    node = rclpy.create_node(
        "paused_clock_operator",
        parameter_overrides=[Parameter("use_sim_time", value=True)],
    )
    try:
        link = SimulatedProtection()
        session = OperatorSession(
            link, monotonic_ns, 100, 100, 1, cli_max_duration_ms=1000
        )
        cli = session.call("connect", "", {"interface": "cli"})["token"]
        session.call("claim", cli, {})
        for target in ("", "forward_low"):
            challenge = session.call("challenge", cli, {})["challenge"]
            result = session.call(
                "input",
                cli,
                {
                    "translation": target,
                    "duration_ms": 70,
                    "remaining_ms": 100,
                    "challenge": challenge,
                },
            )
            assert result["ok"]
        retries = []
        install_timers(node, session.tick, lambda: retries.append(True), 100, 100, 100)
        until = monotonic() + 1
        while not link.stops and monotonic() < until:
            rclpy.spin_once(node, timeout_sec=0.03)
        assert node.get_clock().now().nanoseconds == 0
        assert retries and len(link.stops) == 1
    finally:
        node.destroy_node()
        rclpy.shutdown()
