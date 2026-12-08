import json
import os
import signal
import subprocess
import sys
import time

import pytest
from dogzilla_device_capture.archive import verify_export


def test_formal_round_observes_existing_sources_and_seals_without_motion_owner(
    tmp_path,
):
    import rclpy
    from geometry_msgs.msg import TransformStamped
    from rclpy.qos import DurabilityPolicy, QoSProfile
    from sensor_msgs.msg import LaserScan
    from tf2_msgs.msg import TFMessage

    rclpy.init()
    fixture = rclpy.create_node("synthetic_sensor")
    scan = fixture.create_publisher(LaserScan, "/scan", 10)
    static = fixture.create_publisher(
        TFMessage,
        "/tf_static",
        QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL),
    )
    transform = TransformStamped()
    transform.header.frame_id = "base_link"
    transform.child_frame_id = "laser"
    transform.transform.rotation.w = 1.0
    from copy import deepcopy

    camera = deepcopy(transform)
    camera.child_frame_id = "camera"
    other_camera = deepcopy(camera)
    other_camera.transform.translation.x = 1.0
    static.publish(TFMessage(transforms=[transform, camera, other_camera]))
    msg = LaserScan(
        angle_min=0.0,
        angle_max=4.712389,
        angle_increment=1.5707963,
        range_min=0.1,
        range_max=5.0,
        ranges=[2.0] * 4,
    )
    msg.header.frame_id = "laser"
    args = [
        sys.executable,
        "-m",
        "dogzilla_device_capture.round_session",
        "--root",
        str(tmp_path),
        "observe",
        "--round-id",
        "test-01",
        "--minimum-free-bytes",
        "1",
        "--discovery-s",
        "0.5",
        "--stale-after-s",
        "1",
        "--synthetic",
    ]
    recorder = subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    directory = tmp_path / "test-01"
    deadline = time.monotonic() + 10
    try:
        while time.monotonic() < deadline:
            if recorder.poll() is not None:
                pytest.fail(recorder.communicate()[0])
            msg.header.stamp = fixture.get_clock().now().to_msg()
            scan.publish(msg)
            time.sleep(0.05)
            path = directory / "recorder_health.json"
            if (
                path.exists()
                and json.loads(path.read_text())["sources"]["/scan"]["count"] >= 2
            ):
                break
        else:
            pytest.fail("synthetic scan never written")
        from uuid import uuid4

        from unique_identifier_msgs.msg import UUID

        from dogzilla_capture_interfaces.msg import CaptureEvent, Feedback, SerialChunk
        from dogzilla_interfaces.msg import AxisWrite, MotionCommand, MotionReceipt

        # A sensor evidence publisher starts after discovery. Its fixed subscription
        # must already exist; no legacy control service is provided.
        events = fixture.create_publisher(CaptureEvent, "/capture/device/events", 10)
        feedback = fixture.create_publisher(Feedback, "/capture/device/feedback", 10)
        commands = fixture.create_publisher(MotionCommand, "/motion/command", 10)
        receipts = fixture.create_publisher(MotionReceipt, "/motion/receipt", 32)
        for publisher in (events, feedback, commands, receipts):
            wait_until = time.monotonic() + 2
            while (
                not publisher.get_subscription_count() and time.monotonic() < wait_until
            ):
                time.sleep(0.02)
            assert publisher.get_subscription_count()
        sid, cid = uuid4(), uuid4()
        command = MotionCommand(command_id=UUID(uuid=list(cid.bytes)))
        command.session.session_id = UUID(uuid=list(sid.bytes))
        commands.publish(command)
        write = AxisWrite(
            axis=AxisWrite.X,
            outcome=AxisWrite.SHORT_WRITE,
            expected_bytes=3,
            written_bytes=2,
        )
        receipts.publish(
            MotionReceipt(
                session=command.session,
                command_id=command.command_id,
                stage=MotionReceipt.FAILED,
                writes=[write],
            )
        )
        feedback.publish(
            Feedback(
                session_id=str(sid),
                method="read_motor",
                valid=False,
                error="query_interrupted",
            )
        )
        feedback.publish(Feedback(method="read_battery", valid=True, values=[99.0]))
        events.publish(
            CaptureEvent(
                session_id=str(sid),
                request_id=str(cid),
                kind="AXIS_WRITE",
                detail=json.dumps(
                    {
                        "backend": "vendor",
                        "axis": 1,
                        "outcome": 2,
                        "expected_bytes": 3,
                        "written_bytes": 2,
                    }
                ),
                chunks=[
                    SerialChunk(op="write_request", data=[1, 2, 3]),
                    SerialChunk(op="write", data=[1, 2]),
                ],
            )
        )
        local_stop = uuid4()
        writes = [
            AxisWrite(axis=axis, outcome=1, expected_bytes=9, written_bytes=9)
            for axis in (1, 2, 4, 8)
        ]
        receipts.publish(
            MotionReceipt(
                session=command.session,
                command_id=UUID(uuid=list(local_stop.bytes)),
                device_initiated=True,
                stop_scope=5,
                stage=MotionReceipt.WRITTEN,
                writes=writes,
            )
        )
        # Both receipts attest to the same writes, but the independent event
        # subscriber missed the one for TURN.
        receipts.publish(
            MotionReceipt(
                session=command.session,
                command_id=UUID(uuid=list(local_stop.bytes)),
                device_initiated=True,
                stop_scope=5,
                stage=MotionReceipt.CALL_RETURNED,
                writes=writes,
            )
        )
        for identifier, axis in [(local_stop, axis) for axis in (1, 2, 4)] + [
            (uuid4(), 1)
        ]:
            events.publish(
                CaptureEvent(
                    session_id=str(sid),
                    request_id=str(identifier),
                    kind="AXIS_WRITE",
                    detail=json.dumps(
                        {
                            "backend": "mock",
                            "axis": axis,
                            "outcome": 1,
                            "expected_bytes": 9,
                            "written_bytes": 9,
                        }
                    ),
                )
            )
        wait_until = time.monotonic() + 2
        while time.monotonic() < wait_until:
            if (
                json.loads(path.read_text())["sources"]["/capture/device/events"][
                    "count"
                ]
                >= 5
            ):
                break
            time.sleep(0.02)
        os.kill(recorder.pid, signal.SIGINT)
        log = recorder.communicate(timeout=8)[0]
        assert recorder.returncode == 0, log
        assert verify_export(directory, write_report=False)["round_id"] == "test-01"
        audit = json.loads((directory / "bag_check.json").read_text())
        assert audit["topics"]["/scan"]["count"] >= 2
        assert "/motion/radar_health" in audit["missing_topics"]
        assert audit["topics"]["/tf_static"]["count"] == 1
        platform = json.loads((directory / "platform.json").read_text())
        assert platform["storage_path"] == str(directory) and platform["free_bytes"] > 0
        assert platform["ros_distro"] == "humble" and platform["architecture"]
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "dogzilla_device_capture.archive",
                "consumers",
                "--directory",
                str(directory),
                "--max-ray-gap-rad",
                "2",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        summary = json.loads(result.stdout)
        assert summary["serial_evidence"]["/capture/device/events"][
            "bytes_by_operation"
        ] == {"write_request": 3, "write": 2}
        assert summary["axis_writes"]["matched_command"] == 1
        assert summary["axis_writes"]["matched_device_stop"] == 3
        assert summary["axis_writes"]["no_matching_command"] == 1
        assert summary["axis_writes"]["matched_receipt_axis"] == 4
        assert summary["axis_writes"]["missing_axis_write_events"] == 1
        assert summary["axis_writes"]["missing_device_stop_axis_write_events"] == 1
        assert summary["axis_writes"]["events_by_backend"] == {"vendor": 1, "mock": 4}
        assert summary["axis_writes"]["observed_vendor_tx_bytes"] == 2
        assert summary["feedback"] == {"read_motor:invalid": 1, "read_battery:valid": 1}
        assert summary["feedback_sessions"] == {str(sid): 1, "unbound": 1}
        assert summary["analysis_completed"] and "ok" not in summary
        assert not summary["completeness"]["all_listed_topics_have_messages"]
        assert not summary["completeness"]["all_scan_headers_have_health"]
        assert summary["completeness"]["all_scan_time_transforms_unambiguous"]
        assert summary["field_acceptance"] == "not_evaluated"
        assert summary["scan_time_tf"]["conflicting_children"] == ["camera"]
        assert summary["scan_time_tf"]["available"] == audit["topics"]["/scan"]["count"]
        assert (
            summary["protection"]["full_circle_known"]
            == audit["topics"]["/scan"]["count"]
        )
        assert summary["protection"]["forward_unknown_arc_deg"]["max"] == pytest.approx(
            0.0, abs=1e-4
        )
        assert summary["mapping"]["status"] == "no_result_supplied"
        assert (
            summary["scan_time_tf"]["per_message_publisher_identity"] == "unavailable"
        )
        assert not any(
            "capture/device" in name
            for name, _ in fixture.get_service_names_and_types()
        )
    finally:
        if recorder.poll() is None:
            recorder.kill()
            recorder.wait()
        fixture.destroy_node()
        rclpy.shutdown()
