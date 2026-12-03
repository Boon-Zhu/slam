"""ROS transport for B's five short public services."""

import json
import math
import time
from pathlib import Path
from uuid import UUID

import rclpy
from ament_index_python.packages import get_package_share_directory
from rclpy.clock import Clock, ClockType
from rclpy.executors import ExternalShutdownException
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from rclpy.time import Time
from sensor_msgs.msg import LaserScan
from tf2_ros import Buffer, TransformListener

from dogzilla_interfaces.srv import MappingMutation, MappingQuery
from dogzilla_mapping.bundle import digest
from dogzilla_mapping.protocol import MappingProtocol
from dogzilla_mapping.round_worker import RoundWorker


def identity(message):
    value = UUID(bytes=bytes(message.uuid))
    return str(value) if value.int else None


class MappingService(Node):
    def __init__(self):
        super().__init__("mapping_coordinator")
        root = Path(
            self.declare_parameter("store_directory", "~/dogzilla_maps").value
        ).expanduser()
        timeout = float(self.declare_parameter("worker_timeout_s", 60.0).value)
        sim = bool(self.get_parameter("use_sim_time").value)
        config = (
            Path(get_package_share_directory("dogzilla_mapping"))
            / "config/scan_only.lua"
        )
        self.input_timeout = float(self.declare_parameter("input_timeout_s", 3.0).value)
        if not math.isfinite(self.input_timeout) or self.input_timeout <= 0:
            raise ValueError("input_timeout_s must be positive and finite")
        self.last_valid_scan = time.monotonic()
        self.last_scan_stamp = None
        self.tf_buffer = Buffer()
        self.tf_listener = TransformListener(self.tf_buffer, self)
        self.create_subscription(LaserScan, "/scan", self.scan, qos_profile_sensor_data)

        def factory(round_id):
            worker = RoundWorker(
                round_id,
                root / "rounds" / round_id,
                timeout_s=timeout,
                use_sim_time=sim,
            )
            self.last_valid_scan = time.monotonic()
            self.last_scan_stamp = None
            return worker

        self.protocol = MappingProtocol(
            root,
            factory,
            input_fault=lambda: (
                "SCAN_INPUT_TIMEOUT"
                if time.monotonic() - self.last_valid_scan > self.input_timeout
                else None
            ),
            config_digest=digest(config),
        )
        for operation in (
            "start_round",
            "finish_and_save",
            "retry_save",
            "abandon_round",
        ):
            self.create_service(
                MappingMutation, "mapping/" + operation, self.callback(operation)
            )
        self.create_service(MappingQuery, "mapping/query_state", self.query)
        self.create_timer(
            min(0.2, self.input_timeout / 4),
            self.protocol.monitor,
            clock=Clock(clock_type=ClockType.STEADY_TIME),
        )

    def scan(self, msg):
        stamp = Time.from_msg(msg.header.stamp)
        if (
            not msg.header.frame_id
            or stamp.nanoseconds <= 0
            or (
                self.last_scan_stamp is not None
                and stamp.nanoseconds <= self.last_scan_stamp
            )
            or not math.isfinite(msg.range_min)
            or not math.isfinite(msg.range_max)
            or not math.isfinite(msg.angle_increment)
            or msg.angle_increment <= 0
            or not any(
                math.isfinite(r) and msg.range_min <= r <= msg.range_max
                for r in msg.ranges
            )
        ):
            return
        if msg.header.frame_id != "base_link" and not self.tf_buffer.can_transform(
            "base_link", msg.header.frame_id, stamp
        ):
            return
        self.last_valid_scan = time.monotonic()
        self.last_scan_stamp = stamp.nanoseconds

    def callback(self, operation):
        def handle(request, reply):
            try:
                params = json.loads(request.parameters_json)
            except ValueError:
                params = None
            result = self.protocol.mutate(
                operation,
                request.protocol_version,
                identity(request.request_id),
                identity(request.expected_instance_id),
                identity(request.round_id),
                params,
            )
            reply.result_json = json.dumps(result)
            return reply

        return handle

    def query(self, request, reply):
        result = self.protocol.query(
            request.protocol_version,
            identity(request.request_id),
            identity(request.task_id),
        )
        reply.result_json = json.dumps(result)
        return reply


def main():
    rclpy.init()
    node = MappingService()
    try:
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        node.protocol.__exit__()
        node.destroy_node()
        rclpy.try_shutdown()
