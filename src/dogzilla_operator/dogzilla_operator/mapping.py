"""D's mapping ledger and operator-facing workflow; B remains authoritative."""

import fcntl
import json
import re
import sqlite3
from copy import deepcopy
from pathlib import Path
from time import monotonic
from typing import Protocol

from .link import NIL, Record, new_id, written_stop
from .save_failure import save_failure_options
from .transfer import TransferCoordinator


class MappingLink(Protocol):
    def read(self) -> Record | None: ...
    def send(self, operation: str, payload: Record) -> bool: ...
    def query(self, request_id: str) -> Record | None: ...


class MappingFlow:
    def __init__(
        self,
        link: MappingLink,
        ledger: Path,
        capture_root: Path,
        transfer: TransferCoordinator | None = None,
    ):
        self.link = link
        self.transfer = transfer
        self.capture_root = capture_root.resolve()
        self.lease = ledger.with_suffix(ledger.suffix + ".lock").open("a")
        fcntl.flock(self.lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.ledger = sqlite3.connect(ledger, check_same_thread=False)
        self.ledger.execute("PRAGMA synchronous=FULL")
        self.ledger.execute(
            "CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, "
            "record TEXT NOT NULL, result TEXT)"
        )
        self.ledger.execute(
            "CREATE TABLE IF NOT EXISTS faults (id TEXT PRIMARY KEY, "
            "record TEXT NOT NULL, acknowledgement TEXT)"
        )
        self.ledger.execute(
            "CREATE TABLE IF NOT EXISTS save_preparation (id INTEGER PRIMARY KEY, record TEXT NOT NULL)"
        )
        self.ledger.commit()
        self.snapshot: Record | None = None
        self.available = False
        self.retired: set[str] = set()
        self.runtime_fault = None
        self.capture_fault = None
        self.capture_health: Record | None = None

    def preparation(self) -> Record | None:
        row = self.ledger.execute(
            "SELECT record FROM save_preparation WHERE id=1"
        ).fetchone()
        return json.loads(row[0]) if row else None

    def _save_hold(self, session):
        session.holds.setdefault(
            "MAPPING_SAVE",
            {"code": "SAVING", "alert_id": new_id(), "note": "保存结果待确认"},
        )

    def _busy(self):
        snapshot = self.snapshot or {}
        task = snapshot.get("task") or {}
        active = snapshot.get("active_round") or {}
        return (
            not self.available
            or bool(self.pending())
            or task.get("state") in ("accepted", "running", "unknown", "reconciling")
            or active.get("phase") == "finalizing"
        )

    def pending(self) -> list[Record]:
        return [
            json.loads(row[0])
            for row in self.ledger.execute(
                "SELECT record FROM requests WHERE result IS NULL ORDER BY rowid"
            )
        ]

    def requests(self) -> list[Record]:
        return [
            dict(json.loads(record), result=json.loads(result) if result else None)
            for record, result in self.ledger.execute(
                "SELECT record, result FROM requests ORDER BY rowid"
            )
        ]

    def faults(self) -> list[Record]:
        return [
            dict(json.loads(record), acknowledgement=json.loads(ack) if ack else None)
            for record, ack in self.ledger.execute(
                "SELECT record, acknowledgement FROM faults ORDER BY rowid"
            )
        ]

    def status(self) -> Record:
        return {
            "available": self.available,
            "snapshot": self.snapshot,
            "faults": self.faults(),
            "pending": self.pending(),
            "capture_health": self.capture_health,
            "save_preparation": self.preparation(),
            "busy": self._busy(),
            "save_failure": self.failure_options(),
            "requests": self.requests(),
            "transfer": self.transfer.refresh()
            if self.transfer
            else {"state": "unconfigured"},
            "transfer_allowed": self.transfer_allowed(),
        }

    def failure_options(self, *, committing=False) -> Record:
        options = save_failure_options(self.snapshot, self.available, self._busy())
        if not committing and self.preparation():
            options["move_allowed"] = False
            options["transfer_allowed"] = False
        return options

    def transfer_allowed(self) -> bool:
        return bool(self.transfer and self.failure_options()["transfer_allowed"])

    def _snapshot(self, result: Record) -> bool:
        if (
            result.get("protocol_version") != 1
            or not result.get("instance_id")
            or not isinstance(result.get("status_revision"), int)
            or result["status_revision"] < 0
        ):
            return False
        identity = result["instance_id"]
        if identity in self.retired:
            return False
        if self.snapshot:
            old = self.snapshot["instance_id"]
            if (
                old == identity
                and result["status_revision"] < self.snapshot["status_revision"]
            ):
                return False
            if old != identity:
                self.retired.add(old)
        self.snapshot = deepcopy(result)
        return True

    def _fault(self, session, round_id, source, reason, requester=None):
        if any(
            f["round_id"] == round_id
            and f["source"] == source
            and f["acknowledgement"] is None
            for f in self.faults()
        ):
            return
        alert = {
            "fault_id": new_id(),
            "round_id": round_id,
            "source": source,
            "reason": reason,
            "requester": requester,
            "session": session.binding.copy(),
        }
        with self.ledger:
            self.ledger.execute(
                "INSERT INTO faults VALUES (?, ?, NULL)",
                (alert["fault_id"], json.dumps(alert)),
            )
        self._install_fault(session, alert)

    def _install_fault(self, session, fault):
        key = "MAPPING_FAULT:" + fault["fault_id"]
        if key not in session.holds:
            session.holds[key] = {
                "code": "MAPPING_FAILED",
                "alert_id": fault["fault_id"],
                "note": fault["reason"],
            }
            if session.binding:
                session._stop(session.binding["owner_id"])

    def tick(self, session):
        result = self.link.read()
        self.available = (
            result is not None
            and self._snapshot(result)
            and (result.get("recovery_state") == "ready")
        )
        for pending in self.pending():
            response = self.link.query(pending["request_id"])
            if (
                response
                and self.available
                and self.snapshot
                and response.get("protocol_version") == 1
                and response.get("instance_id") == self.snapshot["instance_id"]
                and response.get("recovery_state") == "ready"
                and isinstance(response.get("status_revision"), int)
                and 0 <= response["status_revision"] <= self.snapshot["status_revision"]
            ):
                if response.get("reason_code") == "NOT_FOUND":
                    self._reconcile_missing(session, pending, response)
                    continue
                request = response.get("request")
                task = response.get("task") or {}
                is_save = pending["operation"] in ("finish_and_save", "retry_save")
                terminal = (
                    request
                    and request.get("disposition") == "rejected"
                    or request
                    and task.get("request_id") == pending["request_id"]
                    and task.get("round_id") == pending["round_id"]
                    and task.get("task_id") == request.get("task_id")
                    and bool(task.get("task_id"))
                    and task.get("state") in ("succeeded", "failed")
                )
                if (
                    request
                    and request.get("request_id") == pending["request_id"]
                    and request.get("operation") == pending["operation"]
                    and request.get("round_id") == pending["round_id"]
                    and (not is_save or terminal)
                    and request.get("disposition")
                    in ("accepted", "executed", "rejected")
                ):
                    with self.ledger:
                        self.ledger.execute(
                            "UPDATE requests SET result=? WHERE id=?",
                            (
                                json.dumps(
                                    dict(request, task=task if is_save else None)
                                ),
                                pending["request_id"],
                            ),
                        )
        active = (self.snapshot or {}).get("active_round")
        runtime = None
        if (
            active
            and active.get("phase")
            in (
                "starting",
                "mapping",
                "faulted",
                "unavailable",
            )
            and (not self.available or active["phase"] in ("faulted", "unavailable"))
        ):
            runtime = (
                active["round_id"],
                active.get("reason_code") or "MAPPING_UNAVAILABLE",
            )
        if runtime and runtime != self.runtime_fault:
            self._fault(session, runtime[0], "runtime", runtime[1])
        self.runtime_fault = runtime
        capture_fault = None
        if active and active["phase"] in ("starting", "mapping"):
            reference = active.get("input_reference")
            if self.capture_reference(reference) is None:
                capture_fault = active["round_id"]
                if self.capture_fault != capture_fault:
                    self._fault(
                        session, capture_fault, "capture", "CAPTURE_INTERRUPTED"
                    )
        self.capture_fault = capture_fault
        if self._busy():
            if "MAPPING_RECONCILE" not in session.holds:
                session.holds["MAPPING_RECONCILE"] = {
                    "code": "SAVING",
                    "alert_id": new_id(),
                    "note": "等待建图请求同步",
                }
                if session.binding and "MAPPING_SAVE" not in session.holds:
                    session._stop(session.binding["owner_id"])
        else:
            session.holds.pop("MAPPING_RECONCILE", None)
        preparation = self.preparation()
        task = (self.snapshot or {}).get("task") or {}
        restricted_failure = bool(
            active
            and task.get("round_id") == active.get("round_id")
            and task.get("state") == "failed"
            and active.get("phase") not in ("saved", "abandoned")
            and not self.failure_options()["move_allowed"]
        )
        if preparation or self._busy() or restricted_failure:
            if "MAPPING_SAVE" not in session.holds and session.binding:
                session._stop(session.binding["owner_id"])
            self._save_hold(session)
        else:
            session.holds.pop("MAPPING_SAVE", None)
        for fault in self.faults():
            if fault["acknowledgement"] is None:
                self._install_fault(session, fault)

    def _reconcile_missing(self, session, pending, response):
        # Negative results must be from the current authoritative revision.
        # An older positive durable disposition is useful, an older absence isn't.
        if (
            response.get("status_revision") != self.snapshot["status_revision"]
            or not pending.get("ledger_id")
            or pending["ledger_id"] != response.get("ledger_id")
            or pending["ledger_id"] != self.snapshot.get("ledger_id")
        ):
            return
        if pending["expected_instance_id"] != response["instance_id"]:
            # B's ready state with the same persistent store identity implies
            # its exclusive owner lock has fenced the replaced executor.
            with self.ledger:
                self.ledger.execute(
                    "UPDATE requests SET result=? WHERE id=?",
                    (
                        json.dumps(
                            {
                                "disposition": "not_accepted",
                                "reason_code": "REPLACED_INSTANCE_NOT_FOUND",
                            }
                        ),
                        pending["request_id"],
                    ),
                )
            return
        if (
            pending["session"] != session.binding
            or session.needs_rebind
            or session.candidate
            or not any(
                c.identity == pending["requester"] for c in session.clients.values()
            )
            or session.operation != NIL
        ):
            return
        state = session.link.read()
        if (
            state.session != session.binding
            or state.reporting == "A_REPORT_STALE"
            or state.reason == "C_STATUS_STALE"
        ):
            return
        operation = pending["operation"]
        active = self.snapshot.get("active_round") or {}
        if operation == "start_round":
            if active or not self.capture_reference(
                pending["parameters"]["input_reference"]
            ):
                return
        elif active.get("round_id") != pending["round_id"]:
            return
        if operation in ("finish_and_save", "retry_save"):
            stop = pending["parameters"]["stop_ref"]
            command_id = stop["command_id"]
            command, receipt = session.link.proof(command_id)
            if (
                "MAPPING_SAVE" not in session.holds
                or session.stop_record.get("command_id") != command_id
                or session.stop_record.get("observed_by") != pending["requester"]
                or not written_stop(session.binding, command_id, command, receipt)
                or receipt.get("event_id") != stop["receipt_reference"]
            ):
                return
        if operation in ("start_round", "abandon_round") and any(
            f["acknowledgement"] is None for f in self.faults()
        ):
            return
        payload = {
            key: pending[key]
            for key in (
                "protocol_version",
                "request_id",
                "expected_instance_id",
                "round_id",
                "parameters",
            )
        }
        try:
            self.link.send(operation, payload)
        except (OSError, RuntimeError):
            pass

    def submit(self, session, conn, operation, round_id, parameters):
        if not self.available or not self.snapshot:
            return {"ok": False, "reason": "MAPPING_NOT_READY"}
        if self.pending():
            return {"ok": False, "reason": "MAPPING_REQUEST_PENDING"}
        payload = {
            "protocol_version": 1,
            "request_id": new_id(),
            "expected_instance_id": self.snapshot["instance_id"],
            "round_id": round_id,
            "parameters": parameters,
        }
        record = dict(
            payload,
            operation=operation,
            requester=conn.identity,
            interface=conn.interface,
            session=session.binding.copy(),
            ledger_id=self.snapshot.get("ledger_id"),
        )
        if operation in ("finish_and_save", "retry_save"):
            command, receipt = session.link.proof(parameters["stop_ref"]["command_id"])
            record["stop_evidence"] = {
                "command": command,
                "receipt": receipt,
                "observation": session.stop_record.copy(),
            }
        with self.ledger:
            self.ledger.execute(
                "INSERT INTO requests VALUES (?, ?, NULL)",
                (payload["request_id"], json.dumps(record)),
            )
            if operation in ("finish_and_save", "retry_save"):
                self.ledger.execute("DELETE FROM save_preparation")
                self._save_hold(session)
        try:
            sent = self.link.send(operation, payload)
        except (OSError, RuntimeError):
            return {
                "ok": False,
                "request_id": payload["request_id"],
                "reason": "OUTCOME_UNKNOWN",
            }
        if not sent:
            with self.ledger:
                self.ledger.execute(
                    "UPDATE requests SET result=? WHERE id=?",
                    (json.dumps({"disposition": "not_sent"}), payload["request_id"]),
                )
        return {
            "ok": sent,
            "request_id": payload["request_id"],
            "reason": "OUTCOME_UNKNOWN" if sent else "REQUEST_NOT_SENT",
        }

    def capture_reference(self, round_id):
        if (
            not isinstance(round_id, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", round_id)
            or round_id == "current"
        ):
            return None
        directory = self.capture_root / round_id
        try:
            if directory.resolve() != directory:
                return None
            state = json.loads((directory / "round.json").read_text())
            health = json.loads((directory / "recorder_health.json").read_text())
            config = json.loads((directory / "recording_config.json").read_text())
            self.capture_health = {
                "round_id": round_id,
                "ready": health.get("ready") is True,
                "waiting": health.get("waiting", []),
                "interrupted": health.get("interrupted", []),
                "scan_count": health.get("sources", {})
                .get("/scan", {})
                .get("count", 0),
                "updated_mono": health.get("updated_mono"),
                "usable": False,
            }
            if (
                config.get("formal_observer") is not True
                or not (directory / "bag").is_dir()
                or health.get("pid") != state.get("pid")
                or health.get("closed") is not False
                or health.get("fatal")
                or not 0 <= monotonic() - health.get("updated_mono", -1) <= 2
                or health.get("sources", {}).get("/scan", {}).get("count", 0) <= 0
                or not health.get("sources", {}).get("/scan", {}).get("ready")
                or health.get("sources", {}).get("/scan", {}).get("interrupted")
                or state.get("round_id") != round_id
                or state.get("mode") != "formal_observer"
                or state.get("state") != "recording_requested"
            ):
                return None
        except (OSError, ValueError, TypeError, AttributeError):
            self.capture_health = {"round_id": round_id, "usable": False}
            return None
        self.capture_health["usable"] = True
        return round_id

    def call(self, session, conn, action, data):
        if action == "mapping_status":
            return {"ok": True, "mapping": self.status()}
        if conn.identity != session.binding.get("owner_id"):
            return {"ok": False, "reason": "OWNER_REQUIRED"}
        if session.candidate or session.needs_rebind:
            return {"ok": False, "reason": "CURRENT_SESSION_REQUIRED"}
        active = (self.snapshot or {}).get("active_round")
        round_id = active["round_id"] if active else None
        live = active and active["phase"] not in ("saved", "abandoned")
        if action == "mapping_transfer":
            if not self.transfer_allowed() or not self.transfer or not self.snapshot:
                return {"ok": False, "reason": "FAILED_ROUND_AND_RECEIVER_REQUIRED"}
            if set(data) - {"kinds", "include_capture", "task_id"}:
                return {"ok": False, "reason": "INVALID_TRANSFER_SELECTION"}
            try:
                receipt = self.transfer.start(
                    self.snapshot,
                    data.get("kinds"),
                    data.get("include_capture", False),
                    **({"task_id": data["task_id"]} if data.get("task_id") else {}),
                )
            except (ValueError, KeyError, TypeError) as exc:
                return {"ok": False, "reason": "TRANSFER_REJECTED", "detail": str(exc)}
            return {"ok": True, "transfer": receipt, "mapping": self.status()}
        if action == "mapping_prepare_save":
            if self._busy() or not live:
                return {"ok": False, "reason": "MAPPING_NOT_READY"}
            retry_of = data.get("retry_of")
            task = self.snapshot.get("task") or {}
            if retry_of is not None:
                if (
                    task.get("task_id") != retry_of
                    or not self.failure_options(committing=True)["retry_allowed"]
                ):
                    return {
                        "ok": False,
                        "reason": self.failure_options(committing=True)["reason"]
                        or "NOT_RETRYABLE",
                    }
            elif task.get("round_id") == round_id:
                return {"ok": False, "reason": "SAVE_ALREADY_ATTEMPTED"}
            preparation = {
                "round_id": round_id,
                "session": session.binding.copy(),
                "retry_of": retry_of,
                "command_id": None,
                "instance_id": self.snapshot["instance_id"],
            }
            with self.ledger:
                self.ledger.execute(
                    "INSERT OR REPLACE INTO save_preparation VALUES (1, ?)",
                    (json.dumps(preparation),),
                )
            self._save_hold(session)
            session._stop(conn.identity)
            preparation["command_id"] = session.stop_record["command_id"]
            with self.ledger:
                self.ledger.execute(
                    "UPDATE save_preparation SET record=? WHERE id=1",
                    (json.dumps(preparation),),
                )
            return session._status(conn)
        if action == "mapping_commit_save":
            preparation = self.preparation()
            if self._busy() or not preparation or not live:
                return {"ok": False, "reason": "SAVE_PREPARATION_REQUIRED"}
            command_id = data.get("command_id")
            state = session.link.read()
            if (
                not command_id
                or command_id != preparation["command_id"]
                or preparation["session"] != session.binding
                or preparation["round_id"] != round_id
                or preparation["instance_id"] != self.snapshot["instance_id"]
                or command_id != session.stop_record.get("command_id")
                or session.stop_record.get("observed_by") != conn.identity
                or state.session != session.binding
                or state.reporting == "A_REPORT_STALE"
                or state.reason == "C_STATUS_STALE"
            ):
                return {"ok": False, "reason": "MATCHED_STOP_REQUIRED"}
            command, receipt = session.link.proof(command_id)
            if not written_stop(session.binding, command_id, command, receipt):
                return {"ok": False, "reason": "MATCHED_STOP_REQUIRED"}
            if not receipt.get("event_id") or receipt["event_id"] == NIL:
                return {"ok": False, "reason": "MATCHED_STOP_REQUIRED"}
            parameters = {
                "stop_ref": {
                    "round_id": round_id,
                    "motion_session_id": session.binding["session_id"],
                    "command_id": command_id,
                    "receipt_reference": receipt["event_id"],
                    "settled_reference": conn.identity + ":" + command_id,
                }
            }
            retry_of = preparation["retry_of"]
            if retry_of:
                task = (self.snapshot or {}).get("task") or {}
                if (
                    task.get("task_id") != retry_of
                    or not self.failure_options(committing=True)["retry_allowed"]
                ):
                    return {"ok": False, "reason": "NOT_RETRYABLE"}
                parameters["retry_of"] = retry_of
            return self.submit(
                session,
                conn,
                "retry_save" if retry_of else "finish_and_save",
                round_id,
                parameters,
            )
        if (
            action in ("mapping_start", "mapping_abandon")
            and not self.available
            and not self.pending()
        ):
            return {"ok": False, "reason": "MAPPING_NOT_READY"}
        if action in ("mapping_start", "mapping_abandon") and (
            self._busy() or self.preparation()
        ):
            return {"ok": False, "reason": "MAPPING_REQUEST_PENDING"}
        if action == "mapping_start":
            if live or any(f["acknowledgement"] is None for f in self.faults()):
                return {"ok": False, "reason": "ROUND_CONFLICT"}
            reference = self.capture_reference(data.get("capture_round"))
            if reference is None:
                return {"ok": False, "reason": "CAPTURE_ROUND_REQUIRED"}
            return self.submit(
                session,
                conn,
                "start_round",
                new_id(),
                {"input_reference": reference, "config_reference": "scan_only"},
            )
        if action == "mapping_quality_fault":
            reason = data.get("reason")
            if not live or not isinstance(reason, str) or not reason.strip():
                return {"ok": False, "reason": "ACTIVE_ROUND_AND_REASON_REQUIRED"}
            self._fault(session, round_id, "quality", reason, conn.identity)
            return session._status(conn)
        if action == "mapping_ack_fault":
            fault = next(
                (
                    f
                    for f in self.faults()
                    if f["fault_id"] == data.get("fault_id")
                    and f["acknowledgement"] is None
                ),
                None,
            )
            if fault is None or not session._status(conn)["stop"].get("written"):
                return {"ok": False, "reason": "CURRENT_FAULT_AND_STOP_REQUIRED"}
            ack = {
                "requester": conn.identity,
                "session": session.binding.copy(),
                "stop": session.stop_record.copy(),
            }
            with self.ledger:
                self.ledger.execute(
                    "UPDATE faults SET acknowledgement=? WHERE id=?",
                    (json.dumps(ack), fault["fault_id"]),
                )
            session.holds.pop("MAPPING_FAULT:" + fault["fault_id"], None)
            session._stop(conn.identity)
            return session._status(conn)
        if action == "mapping_abandon":
            reason = data.get("reason")
            if (
                not live
                or not isinstance(reason, str)
                or not reason.strip()
                or any(f["acknowledgement"] is None for f in self.faults())
            ):
                return {"ok": False, "reason": "ROUND_AND_CONFIRMED_FAULTS_REQUIRED"}
            return self.submit(
                session, conn, "abandon_round", round_id, {"reason": reason}
            )
        return {"ok": False, "reason": "UNKNOWN_MAPPING_ACTION"}
