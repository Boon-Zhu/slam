"""ROS transport for B's five short public services."""

import json
from pathlib import Path
from uuid import UUID

import rclpy
from ament_index_python.packages import get_package_share_directory
from rclpy.node import Node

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
        self.protocol = MappingProtocol(
            root,
            lambda round_id: RoundWorker(
                round_id,
                root / "rounds" / round_id,
                timeout_s=timeout,
                use_sim_time=sim,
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
    except KeyboardInterrupt:
        pass
    finally:
        node.protocol.__exit__()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
