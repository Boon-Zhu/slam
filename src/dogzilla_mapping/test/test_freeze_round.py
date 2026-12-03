"""Exercise the same online Cartographer instance before and after a write failure."""

import json
import math
import signal
import subprocess
import time

import pytest
import rclpy
from ament_index_python.packages import get_package_prefix
from cartographer_ros_msgs.srv import TrajectoryQuery
from sensor_msgs.msg import LaserScan
from std_srvs.srv import Trigger


def wait_for(node, condition, timeout=15):
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "timed out waiting for ROS"
        rclpy.spin_once(node, timeout_sec=0.02)


def take_result(node, client, request):
    assert client.wait_for_service(timeout_sec=10)
    reply = client.call_async(request)
    wait_for(node, reply.done)
    return reply.result()


def feed_until_mapped(node, publisher, query):
    wait_for(node, lambda: publisher.get_subscription_count() > 0)
    scan = LaserScan()
    scan.header.frame_id = "base_link"
    scan.angle_min, scan.angle_max = -math.pi, math.pi
    scan.angle_increment = math.pi / 180
    scan.range_min, scan.range_max = 0.05, 20.0
    scan.ranges = [2.0] * 361
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        scan.header.stamp = node.get_clock().now().to_msg()
        publisher.publish(scan)
        if take_result(
            node, query, TrajectoryQuery.Request(trajectory_id=0)
        ).trajectory:
            return
    pytest.fail("no accepted trajectory data")


def test_freeze_then_retry_native_write(tmp_path):
    prefix = get_package_prefix("dogzilla_mapping")
    output = tmp_path / "round"
    worker = subprocess.Popen(
        [
            f"{prefix}/lib/dogzilla_mapping/mapping_round",
            "--ros-args",
            "-p",
            f"round_directory:={output}",
        ]
    )
    rclpy.init()
    node = rclpy.create_node("mapping_round_test")
    publish = node.create_publisher(LaserScan, "scan", 10)
    query = node.create_client(TrajectoryQuery, "trajectory_query")
    freeze = node.create_client(Trigger, "/mapping_round/freeze")
    write = node.create_client(Trigger, "/mapping_round/write_frozen")
    try:
        assert not take_result(node, write, Trigger.Request()).success
        feed_until_mapped(node, publish, query)
        assert take_result(node, freeze, Trigger.Request()).success
        assert take_result(node, freeze, Trigger.Request()).success
        assert not take_result(node, write, Trigger.Request()).success
        assert worker.poll() is None
        output.mkdir()
        assert take_result(node, write, Trigger.Request()).success
        native = output / "frozen.pbstream"
        frozen = native.read_bytes()
        assert frozen
        assert take_result(node, write, Trigger.Request()).success
        assert native.read_bytes() == frozen

        from dogzilla_mapping.bundle import build_bundle

        bundle = tmp_path / "attempt"
        manifest = build_bundle(native, bundle, round_id="round-a", task_id="attempt-b")
        assert manifest["round_id"] == "round-a"
        assert manifest["task_id"] == "attempt-b"
        assert manifest["readback"]["nodes"] > 0
        assert manifest["readback"]["submaps"] > 0
        assert (bundle / "map.pgm").read_bytes().startswith(b"P5")
        assert json.loads((bundle / "manifest.json").read_text()) == manifest
        damaged = tmp_path / "truncated.pbstream"
        damaged.write_bytes(frozen[: len(frozen) // 2])
        with pytest.raises(subprocess.CalledProcessError):
            build_bundle(damaged, tmp_path / "bad", round_id="round-a", task_id="bad")
        assert not (tmp_path / "bad/manifest.json").exists()
    finally:
        node.destroy_node()
        rclpy.shutdown()
        if worker.poll() is None:
            worker.send_signal(signal.SIGINT)
        try:
            worker.wait(10)
        except subprocess.TimeoutExpired:
            worker.kill()
            worker.wait()


def test_accepted_task_freezes_owned_round_and_publishes_verified_map(tmp_path):
    from dogzilla_mapping.round_worker import RoundWorker
    from dogzilla_mapping.save_tasks import SaveTasks

    round_id = "round-with-store"
    with RoundWorker(round_id, tmp_path / "native", timeout_s=15) as mapper:
        rclpy.init()
        peer = rclpy.create_node("online_round_peer")
        try:
            pub = peer.create_publisher(LaserScan, "/scan", 10)
            query = peer.create_client(
                TrajectoryQuery, mapper.namespace + "/trajectory_query"
            )
            feed_until_mapped(peer, pub, query)
            with SaveTasks(
                tmp_path / "store", mapper.write_source, can_retry=mapper.can_retry
            ) as tasks:
                tasks.start_round(round_id)
                receipt = tasks.accept("req", round_id, stop_id="fresh-four-axis-stop")
                assert receipt["state"] == "accepted"
            with SaveTasks(
                tmp_path / "store", mapper.write_source, can_retry=mapper.can_retry
            ) as tasks:
                result = tasks.query("req")
                assert result["task"]["state"] == "succeeded", result
                assert result["current"]["round_id"] == round_id
            first = mapper.write_source(round_id)
            original = first.read_bytes()
            first.write_bytes(b"truncated native cache")
            regenerated = mapper.write_source(round_id)
            assert regenerated != first
            assert first.read_bytes() == b"truncated native cache"
            assert regenerated.read_bytes() == original
        finally:
            peer.destroy_node()
            rclpy.shutdown()


def test_public_services_drive_real_round_and_save(tmp_path):
    from uuid import UUID, uuid4

    from unique_identifier_msgs.msg import UUID as RosUUID

    from dogzilla_interfaces.srv import MappingMutation, MappingQuery

    def ros_id(value):
        return RosUUID(uuid=list(UUID(value).bytes))

    prefix = get_package_prefix("dogzilla_mapping")
    proc = subprocess.Popen(
        [
            f"{prefix}/lib/dogzilla_mapping/mapping_coordinator",
            "--ros-args",
            "-p",
            f"store_directory:={tmp_path}",
            "-p",
            "worker_timeout_s:=15.0",
        ]
    )
    rclpy.init()
    peer = rclpy.create_node("mapping_public_test")
    try:
        query = peer.create_client(MappingQuery, "/mapping/query_state")
        start = peer.create_client(MappingMutation, "/mapping/start_round")
        finish = peer.create_client(MappingMutation, "/mapping/finish_and_save")
        initial = json.loads(
            take_result(
                peer, query, MappingQuery.Request(protocol_version=1)
            ).result_json
        )
        rid = str(uuid4())

        def mutate(client, parameters):
            return json.loads(
                take_result(
                    peer,
                    client,
                    MappingMutation.Request(
                        protocol_version=1,
                        request_id=ros_id(str(uuid4())),
                        expected_instance_id=ros_id(initial["instance_id"]),
                        round_id=ros_id(rid),
                        parameters_json=json.dumps(parameters),
                    ),
                ).result_json
            )

        result = mutate(
            start, {"input_reference": "capture", "config_reference": "scan_only"}
        )
        assert result["request"]["disposition"] == "accepted"

        def ready():
            state = json.loads(
                take_result(
                    peer, query, MappingQuery.Request(protocol_version=1)
                ).result_json
            )
            return state["active_round"]["phase"] == "mapping"

        wait_for(peer, ready)
        names = [
            name
            for name, _ in peer.get_service_names_and_types()
            if name.startswith("/mapping/round_") and name.endswith("/trajectory_query")
        ]
        assert len(names) == 1
        trajectory = peer.create_client(TrajectoryQuery, names[0])
        pub = peer.create_publisher(LaserScan, "/scan", 10)
        feed_until_mapped(peer, pub, trajectory)
        receipt = mutate(
            finish,
            {
                "stop_ref": {
                    "round_id": rid,
                    "motion_session_id": str(uuid4()),
                    "command_id": str(uuid4()),
                    "receipt_reference": "axis-record",
                    "settled_reference": "onsite-record",
                }
            },
        )
        assert receipt["request"]["disposition"] == "accepted"
        task_id = receipt["request"]["task_id"]

        def terminal():
            state = json.loads(
                take_result(
                    peer,
                    query,
                    MappingQuery.Request(protocol_version=1, task_id=ros_id(task_id)),
                ).result_json
            )
            if state["task"]["state"] in ("accepted", "running"):
                return False
            assert state["task"]["state"] == "succeeded", state
            assert state["current"]["available"]
            assert state["current"]["round_id"] == rid
            return True

        wait_for(peer, terminal)
        # New round without a fresh valid scan must leave mapping, not stay
        # falsely healthy just because the Cartographer process is alive.
        rid = str(uuid4())
        assert (
            mutate(
                start,
                {"input_reference": "capture-next", "config_reference": "scan_only"},
            )["request"]["disposition"]
            == "accepted"
        )

        def scan_fault():
            state = json.loads(
                take_result(
                    peer, query, MappingQuery.Request(protocol_version=1)
                ).result_json
            )
            active = state["active_round"]
            return (
                active
                and active["phase"] == "faulted"
                and active["reason_code"] == "SCAN_INPUT_TIMEOUT"
            )

        wait_for(peer, scan_fault)
        # The real coordinator still owns a live RoundWorker and its private
        # context; SIGINT may invalidate both ROS contexts before cleanup.
        proc.send_signal(signal.SIGINT)
        assert proc.wait(20) == 0
    finally:
        peer.destroy_node()
        rclpy.shutdown()
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
        try:
            proc.wait(20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
