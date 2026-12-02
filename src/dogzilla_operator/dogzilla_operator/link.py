"""Information D sees at the public protection and device interfaces."""

from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5


def new_id() -> str:
    return str(uuid4())


NIL = str(UUID(int=0))
Record = dict[str, Any]


def operator_stop_id(event_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, "urn:dogzilla:operator-stop:" + event_id))


@dataclass
class LinkState:
    protection_epoch: str = NIL
    device_epoch: str = NIL
    bind_token: str = NIL
    session: Record = field(default_factory=dict)
    ready: bool = False
    refresh_operation: str = NIL
    reason: str = "WAITING_FOR_PROTECTION"
    alerts: list[Record] = field(default_factory=list)
    hide_forward_key: bool = False
    pending_rear_ack: str = NIL
    last_command_id: str = NIL
    last_receipt_event_id: str = NIL
    command: Record = field(default_factory=dict)
    receipt: Record = field(default_factory=dict)
    device_stop: Record = field(default_factory=dict)
    radar_fault_id: str = NIL
    device_radar_fault_id: str = NIL
    radar_permission_id: str = NIL
    radar_remaining_ns: int = 0
    reporting: str = "UNKNOWN"
    service_result: Record = field(default_factory=dict)
    bind_failed: bool = False
    operation_id: str = NIL


class ProtectionLink(Protocol):
    def read(self) -> LinkState: ...
    def bind(self, session: Record, request_id: str, token: str) -> None: ...
    def event(
        self,
        session: Record,
        requester: str,
        operation: str,
        event_id: str,
        kind: int,
        alert: str = NIL,
        authorization: str = NIL,
    ) -> None: ...
    def proof(self, command_id: str) -> tuple[Record, Record]: ...


def written_stop(
    session: Record, command_id: str, command: Record, receipt: Record
) -> bool:
    if (
        not command
        or not receipt
        or command.get("session") != session
        or receipt.get("session") != session
    ):
        return False
    if (
        command.get("command_id") != command_id
        or receipt.get("command_id") != command_id
        or command["target"]["kind"] != 5
        or receipt.get("stop_scope") != 5
        or receipt.get("stage") != 4
        or receipt.get("device_initiated") is not False
    ):
        return False
    sequence = command.get("sequence")
    if (
        not sequence
        or sequence != command.get("stop_through_sequence")
        or receipt.get("command_sequence") != sequence
        or receipt.get("stop_through_sequence") != sequence
    ):
        return False
    if any(
        command[key] != receipt.get(key)
        for key in (
            "segment_id",
            "operation_id",
            "stopped_segment_id",
            "stopped_command_id",
            "stopped_kind",
            "capability_revision",
        )
    ):
        return False
    writes = receipt.get("writes", [])
    return [item["axis"] for item in writes] == [1, 2, 4, 8] and all(
        item["outcome"] == 1
        and item["expected_bytes"] > 0
        and item["written_bytes"] == item["expected_bytes"]
        for item in writes
    )
