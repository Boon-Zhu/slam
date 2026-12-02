from collections.abc import Callable
from dataclasses import dataclass
from secrets import token_urlsafe
from threading import RLock
from uuid import UUID

from .link import NIL, ProtectionLink, Record, new_id, operator_stop_id, written_stop


@dataclass
class Connection:
    identity: str
    interface: str
    challenge: str = ""
    issued_ns: int = 0
    armed: bool = False


class OperatorSession:
    """Single serialization point for operator requests and watchdog expiry."""

    def __init__(
        self,
        link: ProtectionLink,
        clock: Callable[[], int],
        window_ms: int,
        freshness_ms: int,
        margin_ms: int,
    ):
        self.lock = RLock()
        self.link, self.clock = link, clock
        self.window_ns = window_ms * 1000000
        self.freshness_ns = freshness_ms * 1000000
        self.margin_ns = margin_ms * 1000000
        self.epoch = new_id()
        self.clients: dict[str, Connection] = {}
        self.binding: Record = {}
        self.stop_record: Record = {}
        self.operation = NIL
        self.translation = self.rotation = ""
        self.deadline_ns = self.hard_deadline_ns = 0
        self.holds: dict[str, Record] = {}
        self.candidate: Connection | None = None
        self.needs_rebind = False

    def call(self, action: str, token: str, data: Record) -> Record:
        with self.lock:
            self.tick()
            if action == "connect":
                if data.get("interface") not in ("browser", "cli"):
                    return {"ok": False, "reason": "INVALID_INTERFACE"}
                token = token_urlsafe(32)
                self.clients[token] = Connection(new_id(), data["interface"])
                return {
                    "ok": True,
                    "token": token,
                    "connection": self.clients[token].identity,
                }
            conn = self.clients.get(token)
            if conn is None:
                return {"ok": False, "reason": "CONNECTION_REQUIRED"}
            if action == "disconnect":
                if conn.identity == self.binding.get("owner_id"):
                    self._stop(conn.identity)
                if conn is self.candidate:
                    self.candidate = None
                del self.clients[token]
                return {"ok": True}
            if action == "status":
                return self._status(conn)
            if action == "claim":
                state = self.link.read()
                if not self.binding or self.needs_rebind:
                    if state.reporting == "A_REPORT_STALE" or NIL in (
                        state.protection_epoch,
                        state.device_epoch,
                        state.bind_token,
                    ):
                        return {"ok": False, "reason": "BIND_UNAVAILABLE"}
                    if self.binding and conn.identity != self.binding["owner_id"]:
                        # Recover even if the old endpoint disconnected. Preserve the former
                        # owner in the recovery binding until this handoff earns its evidence.
                        self._bind(Connection(self.binding["owner_id"], "cli"))
                        self.candidate = conn
                    else:
                        self._bind(conn)
                elif conn.identity != self.binding["owner_id"]:
                    if self.candidate is None:
                        self.candidate = conn
                        self._stop(conn.identity)
                    elif self.candidate != conn:
                        return {"ok": False, "reason": "HANDOFF_IN_PROGRESS"}
                return self._status(conn)
            if action == "settled":
                if (
                    self.candidate
                    and conn != self.candidate
                    and conn.identity != self.binding.get("owner_id")
                ):
                    return {"ok": False, "reason": "HANDOFF_PARTICIPANT_REQUIRED"}
                if not self.candidate and conn.identity != self.binding.get("owner_id"):
                    return {"ok": False, "reason": "OWNER_REQUIRED"}
                stop = self._status(conn)["stop"]
                if (
                    self.needs_rebind
                    or not stop.get("written")
                    or stop["command_id"] != data.get("command_id")
                ):
                    return {"ok": False, "reason": "MATCHED_STOP_REQUIRED"}
                self.stop_record["observed_by"] = conn.identity
                if self.candidate:
                    self._bind(self.candidate)
                return self._status(conn)
            if action == "stop":
                if not self.binding:
                    return {"ok": False, "reason": "NO_BOUND_SESSION"}
                self._stop(conn.identity)
                return self._status(conn)
            if self.binding.get("owner_id") != conn.identity:
                return {"ok": False, "reason": "OWNER_REQUIRED"}
            if action == "challenge":
                conn.challenge, conn.issued_ns = new_id(), self.clock()
                return {
                    "ok": True,
                    "challenge": conn.challenge,
                    "window_ms": self.window_ns // 1000000,
                }
            if action == "input":
                return self._input(conn, data)
            if action == "finish":
                if self.operation != NIL and self.operation == data.get("operation_id"):
                    self._stop(conn.identity)
                return self._status(conn)
            if action in ("ack_rear", "confirm_radar"):
                state = self.link.read()
                kind = 2 if action == "ack_rear" else 3
                expected = state.pending_rear_ack if kind == 2 else state.radar_fault_id
                if (
                    expected == NIL
                    or expected != data.get("alert_id")
                    or state.session != self.binding
                ):
                    return {"ok": False, "reason": "CURRENT_ALERT_REQUIRED"}
                authorization = data.get("human_authorization_id", NIL)
                if kind == 3:
                    try:
                        if (
                            str(UUID(authorization)) != authorization
                            or authorization == NIL
                        ):
                            raise ValueError
                    except (ValueError, AttributeError, TypeError):
                        return {"ok": False, "reason": "HUMAN_AUTHORIZATION_REQUIRED"}
                event_id = new_id()
                if self.operation != NIL:
                    self._stop(conn.identity)
                conn.armed = False
                conn.challenge = ""
                self.link.event(
                    self.binding,
                    conn.identity,
                    NIL,
                    event_id,
                    kind,
                    expected,
                    authorization,
                )
                return {"ok": True, "submitted_event": event_id}
            if action in ("blur", "release"):
                self._stop(conn.identity)
                return self._status(conn)
            return {"ok": False, "reason": "UNKNOWN_ACTION"}

    def _bind(self, conn: Connection) -> None:
        state = self.link.read()
        self.candidate = None
        self.needs_rebind = False
        conn.armed = False
        conn.challenge = ""
        self.stop_record = {}
        self.binding = {
            "version": 1,
            "session_id": new_id(),
            "operator_epoch": self.epoch,
            "owner_id": conn.identity,
            "protection_epoch": state.protection_epoch,
            "device_epoch": state.device_epoch,
        }
        self.link.bind(self.binding, new_id(), state.bind_token)

    def _stop(self, requester: str) -> None:
        for client in self.clients.values():
            client.armed = False
            client.challenge = ""
        event_id = new_id()
        self.stop_record = {
            "event_id": event_id,
            "command_id": operator_stop_id(event_id),
        }
        self.link.event(self.binding, requester, self.operation, event_id, 1)
        self.operation = NIL
        self.translation = self.rotation = ""

    def tick(self) -> None:
        with self.lock:
            state = self.link.read()
            if self.binding:
                self.needs_rebind |= (
                    state.reason == "C_STATUS_STALE"
                    or state.bind_failed
                    or state.device_epoch != self.binding["device_epoch"]
                    or state.protection_epoch != self.binding["protection_epoch"]
                )
            if (
                self.candidate
                and not self.stop_record
                and state.session == self.binding
                and state.ready
            ):
                self._stop(self.candidate.identity)
            if self.operation != NIL and (
                self.clock() >= self.deadline_ns
                or self.needs_rebind
                or not state.ready
                or state.pending_rear_ack != NIL
                or state.session != self.binding
            ):
                self._stop(self.binding["owner_id"])

    def _input(self, conn: Connection, data: Record) -> Record:
        now = self.clock()
        if not conn.challenge or data.get("challenge") != conn.challenge:
            return {"ok": False, "reason": "FRESH_CHALLENGE_REQUIRED"}
        conn.challenge = ""
        issued = conn.issued_ns
        if now >= issued + self.window_ns:
            return {"ok": False, "reason": "EXPIRED_CHALLENGE"}
        translation, rotation = data.get("translation", ""), data.get("rotation", "")
        if translation not in (
            "",
            "forward_low",
            "backward_low",
            "left_low",
            "right_low",
            "forward_left_low",
            "forward_right_low",
            "backward_left_low",
            "backward_right_low",
        ):
            return {"ok": False, "reason": "INVALID_TRANSLATION"}
        if rotation not in ("", "turn_left_low", "turn_right_low"):
            return {"ok": False, "reason": "INVALID_ROTATION"}
        if not translation and not rotation:
            if self.operation != NIL:
                self._stop(conn.identity)
            conn.armed = True
            return self._status(conn)
        if not conn.armed:
            return {"ok": False, "reason": "RELEASE_REQUIRED"}
        if not self._status(conn)["ready"]:
            conn.armed = False
            return {"ok": False, "reason": "MOTION_NOT_READY"}
        remaining = data.get("remaining_ms")
        if type(remaining) is not int or not 0 < remaining <= 2**31:
            return {"ok": False, "reason": "POSITIVE_LEASE_REQUIRED"}
        deadline = (
            issued
            + min(remaining * 1000000, self.window_ns, self.freshness_ns)
            - self.margin_ns
        )
        if conn.interface == "cli":
            duration = data.get("duration_ms")
            if type(duration) is not int or not 0 < duration <= 2**31:
                return {"ok": False, "reason": "CLI_DURATION_REQUIRED"}
            if self.operation == NIL:
                self.hard_deadline_ns = issued + duration * 1000000 - self.margin_ns
            deadline = min(deadline, self.hard_deadline_ns)
        if now >= deadline:
            return {"ok": False, "reason": "LEASE_EXPIRED"}
        if self.operation == NIL:
            self.operation = new_id()
        self.deadline_ns = deadline
        self.translation, self.rotation = translation, rotation
        return self._status(conn)

    def input_snapshot(self) -> Record:
        with self.lock:
            self.tick()
            remaining = (
                max(0, self.deadline_ns - self.clock()) if self.operation != NIL else 0
            )
            return {
                "session": self.binding.copy(),
                "operation_id": self.operation,
                "translation": self.translation,
                "rotation": self.rotation,
                "remaining_ns": remaining,
                "observation_mode": 1 if remaining else 0,
                "observation_id": NIL,
                "external_holds": list(self.holds.values()),
            }

    def _status(self, conn: Connection) -> Record:
        state = self.link.read()
        if self.stop_record:
            key = self.stop_record["command_id"]
            self.stop_record["written"] = written_stop(
                self.binding, key, *self.link.proof(key)
            )
        configured = (
            self.window_ns > self.margin_ns >= 0 and self.freshness_ns > self.margin_ns
        )
        blocked = bool(
            not configured
            or self.needs_rebind
            or self.candidate
            or state.pending_rear_ack != NIL
            or self.holds
            or (self.stop_record and not self.stop_record["written"])
        )
        return {
            "ok": True,
            "connection": conn.identity,
            "owner": self.binding.get("owner_id"),
            "refresh_ms": max(1, min(self.window_ns, self.freshness_ns) // 4000000),
            "session": self.binding.copy(),
            "operation_id": self.operation,
            "active_holds": list(self.holds.values()),
            "alerts": state.alerts,
            "hide_forward_key": state.hide_forward_key,
            "pending_rear_ack": state.pending_rear_ack,
            "command": state.command,
            "receipt": state.receipt,
            "device_stop": state.device_stop,
            "reporting": state.reporting,
            "service_result": state.service_result,
            "radar_fault_id": state.radar_fault_id,
            "device_radar_fault_id": state.device_radar_fault_id,
            "radar_permission_id": state.radar_permission_id,
            "radar_remaining_ns": state.radar_remaining_ns,
            "stop": self.stop_record.copy(),
            "ready": not blocked and state.ready and state.session == self.binding,
            "reason": (
                "TIMING_UNCONFIGURED"
                if not configured
                else "REBIND_REQUIRED"
                if self.needs_rebind
                else "HANDOFF_WAITING_FOR_SETTLE"
                if self.candidate
                else "STOP_RECEIPT_PENDING"
                if self.stop_record and not self.stop_record["written"]
                else state.reason
            ),
        }
