"""Nonblocking ROS transport for the D/B service protocol."""

import json
from time import monotonic_ns
from uuid import UUID

from dogzilla_interfaces.srv import MappingMutation, MappingQuery

from .link import NIL


class RosMapping:
    def __init__(self, node, status_ms, retry_ms):
        self.clients = {
            operation: node.create_client(MappingMutation, "mapping/" + operation)
            for operation in (
                "start_round",
                "finish_and_save",
                "retry_save",
                "abandon_round",
            )
        }
        self.reader = node.create_client(MappingQuery, "mapping/query_state")
        self.status_ns = status_ms * 1000000
        # Read freshness and mutating-service retry cadence are independent.
        # Refresh before the current read expires even when bind retry is slow.
        self.retry_ns = min(retry_ms * 1000000, self.status_ns // 2)
        self.readers = {}
        self.results = {}
        self.writes = {}

    def _query(self, key):
        now = monotonic_ns()
        if key in self.readers:
            future, sent_at = self.readers[key]
            if future.done():
                del self.readers[key]
                try:
                    self.results[key] = (
                        json.loads(future.result().result_json),
                        sent_at,
                    )
                except (ValueError, RuntimeError, AttributeError):
                    pass
            elif now - sent_at >= self.status_ns:
                self.reader.remove_pending_request(future)
                del self.readers[key]
        value, received_at = self.results.get(key, (None, 0))
        if (
            key not in self.readers
            and self.reader.service_is_ready()
            and now - received_at >= self.retry_ns
        ):
            request = MappingQuery.Request()
            request.protocol_version = 1
            request.request_id.uuid = list(UUID(key).bytes)
            request.task_id.uuid = list(UUID(NIL).bytes)
            self.readers[key] = (self.reader.call_async(request), now)
        return value if now - received_at < self.status_ns else None

    def read(self):
        for key, (client, future, at) in list(self.writes.items()):
            if future.done():
                # Mutation replies can be stale or conflict dispositions; D
                # reconciles only independent durable request queries.
                del self.writes[key]
            elif monotonic_ns() - at >= self.status_ns:
                client.remove_pending_request(future)
                del self.writes[key]
        if not self.reader.service_is_ready() or not all(
            client.service_is_ready() for client in self.clients.values()
        ):
            self.results.clear()
            for future, _ in self.readers.values():
                self.reader.remove_pending_request(future)
            self.readers.clear()
            return None
        return self._query(NIL)

    def query(self, request_id):
        return self._query(request_id)

    def send(self, operation, payload):
        key = payload["request_id"]
        if key in self.writes:
            return True
        client = self.clients[operation]
        if not client.service_is_ready():
            return False
        request = MappingMutation.Request()
        request.protocol_version = payload["protocol_version"]
        for field in ("request_id", "expected_instance_id", "round_id"):
            getattr(request, field).uuid = list(UUID(payload[field]).bytes)
        request.parameters_json = json.dumps(payload["parameters"], sort_keys=True)
        self.results.pop(key, None)
        self.writes[key] = (
            client,
            client.call_async(request),
            monotonic_ns(),
        )
        return True
