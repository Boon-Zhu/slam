"""Run D/C/A endpoints in an isolated DDS context with a mock device peer."""

import math
import time
import uuid

import rclpy
from dogzilla_interfaces.msg import (
    AxisWrite,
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
from dogzilla_interfaces.srv import BindMotionSession
from dogzilla_motion_protection.node import ProtectionNode
from geometry_msgs.msg import TransformStamped
from rclpy.executors import SingleThreadedExecutor
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile
from sensor_msgs.msg import LaserScan
from tf2_ros import StaticTransformBroadcaster
from unique_identifier_msgs.msg import UUID


def uid():
    return UUID(uuid=list(uuid.uuid4().bytes))


def test_bind_through_mock_device_publishes_correlated_recovery_stop():
    params = {
        "challenge_period_ms": 20,
        "challenge_window_ms": 500,
        "peer_timeout_ms": 3000,
        "type_change_pause_ms": 30,
        "recovery_settle_ms": 20,
        "radar_permission_ms": 100,
        "tread_max_duration_ms": 100,
        "scan_max_age_ms": 400,
        "radar_recovery_ms": 15,
        "clock_margin_ms": 1,
        "rear_stop_m": 0.25,
        "rear_resume_m": 0.35,
        "turn_stop_m": 0.5,
        "turn_resume_m": 0.6,
        "translation_stop_m": 0.65,
        "tread_envelope_m": 0.15,
        "tread_drift_m": 0.08,
        "max_ray_gap_rad": 0.03,
    }
    args = ["--ros-args"]
    for name, value in params.items():
        args.extend(["-p", f"{name}:={value}"])
    rclpy.init(args=args)
    c = ProtectionNode()
    peer = Node("protection_test_peer")
    executor = SingleThreadedExecutor()
    executor.add_node(c)
    executor.add_node(peer)
    try:
        durable = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)
        states, stops, requests = [], [], []
        peer.create_subscription(MotionStatus, "motion/status", states.append, durable)
        peer.create_subscription(MotionCommand, "motion/stop", stops.append, 10)
        pub = peer.create_publisher(MotionCapabilities, "motion/capabilities", durable)

        def bind(req, res):
            requests.append(req)
            res.request_id = req.request_id
            res.accepted = True
            res.reason = "OK"
            return res

        peer.create_service(BindMotionSession, "motion/bind_device", bind)
        client = peer.create_client(BindMotionSession, "motion/bind_control")
        cap = MotionCapabilities(
            version=1,
            device_epoch=uid(),
            bind_token=uid(),
            revision=1,
            body_frame="base_link",
        )
        forward = MotionTarget(kind=1, representation=1, profile="forward_low")
        cap.exclusive_control = True
        cap.profiles = [
            MotionProfile(
                target=forward, availability=3, axis_mask=1, max_segment_ns=600_000_000
            )
        ]
        pub.publish(cap)

        def until(condition):
            end = time.monotonic() + 4
            while time.monotonic() < end and not condition():
                executor.spin_once(timeout_sec=0.01)
            assert condition()

        until(
            lambda: (
                states
                and client.service_is_ready()
                and pub.get_subscription_count() > 0
            )
        )
        time.sleep(0.05)
        for _ in range(20):
            executor.spin_once(timeout_sec=0.005)
        s = MotionSession(
            version=1,
            device_epoch=cap.device_epoch,
            operator_epoch=uid(),
            session_id=uid(),
            protection_epoch=states[-1].session.protection_epoch,
            owner_id=uid(),
        )
        req = BindMotionSession.Request(
            session=s, expected_bind_token=states[-1].bind_token, request_id=uid()
        )
        future = client.call_async(req)
        until(lambda: future.done())
        assert future.result().accepted
        until(lambda: stops)
        assert (
            requests[0].session == s
            and requests[0].expected_bind_token == cap.bind_token
        )
        assert stops[0].session == s and stops[0].target.kind == 5
        retry = client.call_async(req)
        until(lambda: retry.done())
        assert retry.result().accepted and len(requests) == 1
        scan_pub = peer.create_publisher(LaserScan, "scan", 1)
        health_pub = peer.create_publisher(RadarHealth, "motion/radar_health", 1)
        receipt_pub = peer.create_publisher(MotionReceipt, "motion/receipt", 32)
        input_pub = peer.create_publisher(OperationInput, "motion/input", 1)
        command_challenges = peer.create_publisher(
            MotionChallenge, "motion/command_challenge", 1
        )
        from rclpy.qos import qos_profile_sensor_data

        received = []
        peer.create_subscription(
            MotionCommand, "motion/command", received.append, qos_profile_sensor_data
        )
        tf = StaticTransformBroadcaster(peer)
        transform = TransformStamped()
        transform.header.frame_id, transform.child_frame_id = "base_link", "laser"
        transform.header.stamp = peer.get_clock().now().to_msg()
        transform.transform.rotation.w = 1.0
        tf.sendTransform(transform)
        operation, moving = uid(), False
        sequence = 0

        def input_reply(challenge):
            nonlocal sequence
            sequence += 1
            msg = OperationInput(
                session=s,
                sequence=sequence,
                lease=MotionLease(
                    token=challenge.token, remaining_ns=300_000_000 if moving else 0
                ),
            )
            if moving:
                (
                    msg.operation_id,
                    msg.observation_mode,
                    msg.translation_valid,
                    msg.translation,
                ) = operation, 1, True, forward
            input_pub.publish(msg)

        peer.create_subscription(
            MotionChallenge,
            "motion/input_challenge",
            input_reply,
            qos_profile_sensor_data,
        )
        scan_count = 0

        def scan_and_challenge():
            nonlocal scan_count
            scan_count += 1
            scan = LaserScan(
                angle_min=-math.pi,
                angle_increment=math.pi / 180,
                range_min=0.05,
                range_max=8.0,
                ranges=[2.0] * 360,
            )
            scan.header.stamp = peer.get_clock().now().to_msg()
            scan.header.frame_id = "laser"
            scan_pub.publish(scan)
            health_pub.publish(
                RadarHealth(
                    device_epoch=cap.device_epoch,
                    health=1,
                    sequence=scan_count,
                    has_scan=True,
                    scan_header=scan.header,
                    valid_rays=360,
                )
            )
            command_challenges.publish(
                MotionChallenge(
                    session=s, token=uid(), window_ns=300_000_000, purpose=2
                )
            )
            pub.publish(cap)

        peer.create_timer(0.025, scan_and_challenge)
        stop = stops[0]
        receipt_pub.publish(
            MotionReceipt(
                session=s,
                event_id=uid(),
                command_id=stop.command_id,
                command_sequence=stop.sequence,
                capability_revision=1,
                stop_scope=5,
                stop_through_sequence=stop.sequence,
                stage=4,
                writes=[
                    AxisWrite(axis=a, outcome=1, expected_bytes=9, written_bytes=9)
                    for a in (1, 2, 4, 8)
                ],
            )
        )
        until(
            lambda: (
                states[-1].ready
                and all(a.code != "RADAR_FAULT" for a in states[-1].alerts)
            )
        )
        moving = True
        until(lambda: received)
        assert received[-1].operation_id == operation and received[-1].target == forward
    finally:
        executor.shutdown()
        peer.destroy_node()
        c.destroy_node()
        rclpy.shutdown()
