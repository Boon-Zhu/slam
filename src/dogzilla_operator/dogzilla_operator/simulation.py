"""Deterministic C/A fixture. All feedback is software-generated."""

from .link import NIL, LinkState, Record, new_id, operator_stop_id


class SimulatedProtection:
    def __init__(self) -> None:
        self.state = LinkState(
            protection_epoch=new_id(),
            device_epoch=new_id(),
            bind_token=new_id(),
            reason="SIMULATED",
            reporting="SIMULATED",
        )
        self.stops: dict[str, tuple[Record, Record]] = {}
        self.sequence = 0

    def read(self) -> LinkState:
        return self.state

    def bind(self, session: Record, request_id: str, token: str) -> None:
        if token == self.state.bind_token:
            self.state.session = session.copy()
            self.state.ready = True
            self.state.bind_token = new_id()

    def event(
        self,
        session: Record,
        requester: str,
        operation: str,
        event_id: str,
        kind: int,
        alert: str = NIL,
        authorization: str = NIL,
    ) -> None:
        if kind != 1 or session != self.state.session:
            return
        key = operator_stop_id(event_id)
        if key in self.stops:
            return
        self.sequence += 1
        common = {
            "session": session,
            "command_id": key,
            "operation_id": operation,
            "capability_revision": 1,
            "segment_id": NIL,
            "stopped_command_id": NIL,
            "stopped_segment_id": NIL,
            "stopped_kind": 0,
            "stop_through_sequence": self.sequence,
        }
        command = dict(common, target={"kind": 5}, sequence=self.sequence)
        receipt: Record = dict(
            common,
            event_id=new_id(),
            command_sequence=self.sequence,
            stage=4,
            stop_scope=5,
            device_initiated=False,
            writes=[
                {"axis": axis, "outcome": 1, "expected_bytes": 9, "written_bytes": 9}
                for axis in (1, 2, 4, 8)
            ],
        )
        self.stops[key] = command, receipt
        self.state.command, self.state.receipt = self.stops[key]
        self.state.last_command_id, self.state.last_receipt_event_id = (
            key,
            receipt["event_id"],
        )
        self.state.operation_id = NIL

    def consume(self, snapshot: Record) -> None:
        if not snapshot["remaining_ns"] or snapshot["session"] != self.state.session:
            return
        self.sequence += 1
        profile = snapshot["translation"] or snapshot["rotation"]
        self.state.operation_id = snapshot["operation_id"]
        command_id = new_id()
        self.state.command = {
            "session": self.state.session,
            "operation_id": self.state.operation_id,
            "command_id": command_id,
            "sequence": self.sequence,
            "reason": "SIMULATED_CLEAR",
            "target": {"kind": 1 if snapshot["translation"] else 2, "profile": profile},
        }
        self.state.receipt = {
            "session": self.state.session,
            "operation_id": self.state.operation_id,
            "command_id": command_id,
            "command_sequence": self.sequence,
            "stage": 4,
            "reason": "SIMULATED",
            "event_id": new_id(),
        }

        self.state.last_command_id = command_id
        self.state.last_receipt_event_id = self.state.receipt["event_id"]

    def proof(self, command_id: str) -> tuple[Record, Record]:
        return self.stops.get(command_id, ({}, {}))
