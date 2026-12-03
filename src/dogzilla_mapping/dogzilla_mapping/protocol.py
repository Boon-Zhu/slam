"""Public mapping v1 contract over the same durable ledger as SaveTasks."""

from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from dogzilla_mapping.bundle import build_bundle, digest
from dogzilla_mapping.save_tasks import OutcomeUnknown, SaveTasks


def canonical_uuid(value: Any) -> bool:
    try:
        return (
            isinstance(value, str)
            and str(UUID(value)) == value
            and UUID(value).int != 0
        )
    except ValueError:
        return False


class MappingProtocol:
    """Own a single store; short mutations and authoritative read snapshots."""

    def __init__(
        self,
        root: Path,
        worker_factory,
        *,
        config_digest: str,
        candidate_version: str = "scan_only",
        export=build_bundle,
        input_fault=lambda: None,
    ):
        self.root = root.resolve()
        self.factory = worker_factory
        self.config_digest = config_digest
        self.input_fault = input_fault
        self.file_cache: dict[Path, tuple[tuple[int, ...], str | None]] = {}
        self.file_pending: dict[Path, tuple[tuple[int, ...], Future[str]]] = {}
        self.file_lock = threading.Lock()
        self.file_pool = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="map-health"
        )
        self.candidate_version = candidate_version
        self.worker = None
        self.guard = threading.RLock()
        self.instance_id = str(uuid4())
        self.store = None
        self.diagnostic = None
        self.revision = 0
        self.authority_signature = None
        self.ledger_id = None
        try:
            self.store = SaveTasks(
                self.root,
                self._source,
                can_retry=self._can_retry,
                export=export,
                tolerate_current_damage=True,
                on_bundle_ready=self._prewarm_bundle,
            )
            self.instance_id = self.store.instance_id
            with self.store.transaction() as db:
                tables = {
                    row[0]
                    for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                if (
                    "protocol_identity" in tables
                    and not {"requests", "round_metadata"} <= tables
                ):
                    raise OutcomeUnknown("PROTOCOL_LEDGER_INCOMPLETE")
                db.execute("""CREATE TABLE IF NOT EXISTS protocol_identity(
                    id INTEGER PRIMARY KEY CHECK(id=1), ledger_id TEXT NOT NULL)""")
                if "protocol_identity" not in tables:
                    db.execute(
                        "INSERT INTO protocol_identity VALUES(1,?)",
                        (str(uuid4()),),
                    )
                identity = db.execute(
                    "SELECT ledger_id FROM protocol_identity"
                ).fetchone()
                if not identity or not canonical_uuid(identity[0]):
                    raise OutcomeUnknown("PROTOCOL_LEDGER_ID_INVALID")
                self.ledger_id = identity[0]
                db.execute("""CREATE TABLE IF NOT EXISTS requests(
                    request_id TEXT PRIMARY KEY, payload TEXT NOT NULL,
                    operation TEXT NOT NULL, round_id TEXT NOT NULL,
                    disposition TEXT NOT NULL, reason_code TEXT, task_id TEXT)""")
                db.execute("""CREATE TABLE IF NOT EXISTS round_metadata(
                    round_id TEXT PRIMARY KEY, input_reference TEXT,
                    config_reference TEXT, config_digest TEXT, candidate_version TEXT,
                    phase TEXT NOT NULL, reason_code TEXT)""")
                db.execute("""UPDATE round_metadata SET phase='unavailable',
                    reason_code='OWNER_RESTARTED' WHERE round_id IN
                    (SELECT active_round FROM state)""")
        except (OSError, sqlite3.Error, OutcomeUnknown) as exc:
            self.diagnostic = str(exc)
            if self.store:
                self.store.__exit__()
                self.store = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        if self.store:
            self.store.pool.shutdown(wait=True)
        try:
            self._close_worker()
        finally:
            try:
                self.file_pool.shutdown(wait=True, cancel_futures=True)
            finally:
                if self.store:
                    self.store.__exit__()

    def _close_worker(self):
        worker, self.worker = self.worker, None
        if worker is not None:
            worker.close()

    def _source(self, round_id):
        if self.worker is None:
            raise RuntimeError("ROUND_SOURCE_LOST")
        if hasattr(self.worker, "on_frozen"):
            self.worker.on_frozen = lambda: self._native_stage(round_id)
        return self.worker.write_source(round_id)

    def _native_stage(self, round_id):
        assert self.store
        with self.store.transaction() as db:
            db.execute(
                "UPDATE tasks SET phase='native_write' WHERE round_id=? AND state='running'",
                (round_id,),
            )
            db.execute("UPDATE state SET revision=revision+1")

    def _can_retry(self, round_id):
        return self.worker is not None and self.worker.can_retry(round_id)

    def _start(self, round_id):
        try:
            self._close_worker()
            self.worker = self.factory(round_id)
            phase, reason = "mapping", None
        except Exception as exc:  # noqa: BLE001 -- worker startup failure is observable
            phase, reason = "faulted", str(exc)
        assert self.store
        with self.store.transaction() as db:
            db.execute(
                "UPDATE round_metadata SET phase=?,reason_code=? WHERE round_id=?",
                (phase, reason, round_id),
            )
            db.execute("UPDATE state SET revision=revision+1")

    def _disposition(
        self,
        request_id,
        operation,
        round_id,
        disposition,
        reason_code=None,
        task_id=None,
    ):
        return {
            "request_id": request_id,
            "operation": operation,
            "round_id": round_id,
            "disposition": disposition,
            "reason_code": reason_code,
            "task_id": task_id,
        }

    @staticmethod
    def _file_key(path: Path) -> tuple[int, ...]:
        info = path.stat()
        return (
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )

    def _verified_digest(self, path: Path, key: tuple[int, ...]) -> str:
        # Never bind the digest of a replacement inode or a changing file to
        # the old fingerprint.
        if self._file_key(path) != key:
            raise OSError("artifact changed before checksum")
        checksum = digest(path)
        if self._file_key(path) != key:
            raise OSError("artifact changed during checksum")
        return checksum

    def _prewarm_bundle(self, directory: Path) -> None:
        # This callback runs on the save worker. Verify identities again against
        # the manifest, so publication has a ready cache rather than requiring
        # the first status query to perform large file I/O.
        manifest = directory / "manifest.json"
        expected = json.loads(manifest.read_text())["files"]
        verified = {}
        for name in ("map.pbstream", "map.pgm", "map.yaml", "manifest.json"):
            path = directory / name
            key = self._file_key(path)
            checksum = self._verified_digest(path, key)
            if name != "manifest.json" and checksum != expected[name]:
                raise ValueError("artifact changed before publication")
            verified[path] = (key, checksum)
        with self.file_lock:
            self.file_cache.update(verified)

    def _file_identity(self, path: Path) -> tuple[int, str | None]:
        key = self._file_key(path)
        with self.file_lock:
            cached = self.file_cache.get(path)
            if cached is not None and cached[0] == key:
                if cached[1] is None:
                    raise OSError("artifact checksum failed")
                return key[2], cached[1]
            pending = self.file_pending.get(path)
            if pending is not None:
                old_key, future = pending
                if not future.done():
                    return key[2], None
                del self.file_pending[path]
                if old_key == key:
                    try:
                        checksum = future.result()
                    except OSError:
                        self.file_cache[path] = (key, None)
                        raise
                    # The metadata may have changed between completion and
                    # this read. Revalidate before exposing the reference.
                    if self._file_key(path) == key:
                        self.file_cache[path] = (key, checksum)
                        return key[2], checksum
                    return key[2], None
            future = self.file_pool.submit(self._verified_digest, path, key)
            self.file_pending[path] = (key, future)
            return key[2], None

    def _files(self, task):
        if not task or task["state"] in (
            "accepted",
            "running",
            "unknown",
            "reconciling",
        ):
            return []
        directory = self.root / "bundles" / task["task_id"]
        expected = {}
        try:
            expected = json.loads((directory / "manifest.json").read_text())["files"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if not isinstance(expected, dict):
            expected = {}
        entries = []
        for name, kind in (
            ("map.pbstream", "pbstream"),
            ("map.pgm", "pgm"),
            ("map.yaml", "yaml"),
            ("manifest.json", "manifest"),
        ):
            path = directory / name
            state, size, checksum = "missing", None, None
            try:
                if path.is_file():
                    size, checksum = self._file_identity(path)
                    wanted = (
                        task["manifest"] if kind == "manifest" else expected.get(name)
                    )
                    if checksum is None:
                        state = "verifying"
                    else:
                        state = (
                            "damaged" if wanted and wanted != checksum else "available"
                        )
            except OSError:
                state = "damaged"
            entries.append(
                {
                    "round_id": task["round_id"],
                    "task_id": task["task_id"],
                    "kind": kind,
                    "state": state,
                    "reference": str(path) if state == "available" else None,
                    "size": size,
                    "digest": checksum,
                }
            )
        if task["state"] == "failed":
            for path in sorted(
                (self.root / "rounds" / task["round_id"]).glob("frozen*.pbstream")
            ):
                try:
                    if not path.is_file():
                        continue
                    size, checksum = self._file_identity(path)
                    entries.append(
                        {
                            "round_id": task["round_id"],
                            "task_id": task["task_id"],
                            "kind": "pbstream",
                            "state": "available"
                            if checksum is not None
                            else "verifying",
                            "reference": str(path) if checksum is not None else None,
                            "size": size,
                            "digest": checksum,
                        }
                    )
                except OSError:
                    continue
        return entries

    def _task(self, db, row):
        if not row:
            return None
        assert self.store
        task = self.store._task(row)
        used = db.execute(
            "SELECT count(*) FROM tasks WHERE round_id=? AND retry_of IS NOT NULL",
            (row["round_id"],),
        ).fetchone()[0]
        retryable = bool(task["retryable"]) and used < 2
        return {
            "request_id": row["request_id"],
            "task_id": row["task_id"],
            "round_id": row["round_id"],
            "accepted_instance_id": row["accepted_instance"],
            "retry_of": row["retry_of"],
            "state": task["state"],
            "phase": row["phase"],
            "reason_code": task["reason"],
            "detail": task["reason"],
            "retryable": retryable,
            "not_retryable_reason": None
            if retryable
            else ("RETRY_LIMIT_REACHED" if used >= 2 else "NOT_RETRYABLE"),
        }

    def monitor(self):
        with self.guard:
            if not self.store:
                return
            try:
                with self.store.transaction() as db:
                    row = db.execute(
                        "SELECT round_metadata.* FROM round_metadata JOIN state ON active_round=round_id WHERE phase='mapping' AND NOT EXISTS (SELECT 1 FROM tasks WHERE tasks.round_id=active_round)"
                    ).fetchone()
                    if not row:
                        return
                    process = getattr(self.worker, "process", None)
                    fault = (
                        "WORKER_EXITED"
                        if process is not None and process.poll() is not None
                        else self.input_fault()
                    )
                    if fault:
                        db.execute(
                            "UPDATE round_metadata SET phase='faulted',reason_code=? WHERE round_id=?",
                            (fault, row["round_id"]),
                        )
                        db.execute("UPDATE state SET revision=revision+1")
            except (sqlite3.Error, OSError):
                return

    def query(self, protocol_version=1, request_id=None, task_id=None):
        with self.guard:
            self.monitor()
            return self._query(protocol_version, request_id, task_id)

    def _query(self, version, request_id, task_id):
        result = {
            "protocol_version": 1,
            "instance_id": self.instance_id,
            "ledger_id": self.ledger_id,
            "recovery_state": "ready",
            "active_round": None,
            "task": None,
            "current": None,
            "files": [],
            "request": None,
            "reason_code": None,
        }
        signature = None
        if self.store is None:
            result.update(
                recovery_state="unknown",
                reason_code="RECOVERY_PENDING",
                detail=self.diagnostic,
            )
        else:
            try:
                with self.store.transaction() as db:
                    state = db.execute("SELECT * FROM state").fetchone()
                    active = state["active_round"]
                    # Compute selector-independent health under the same ledger
                    # transaction. Historical file health is also public state.
                    tasks = db.execute("SELECT * FROM tasks ORDER BY rowid").fetchall()
                    task_views = {
                        item["task_id"]: self._task(db, item) for item in tasks
                    }
                    file_views = {item["task_id"]: self._files(item) for item in tasks}
                    signature = (state["revision"], task_views, file_views)
                    if request_id:
                        request = db.execute(
                            "SELECT * FROM requests WHERE request_id=?", (request_id,)
                        ).fetchone()
                        if request:
                            result["request"] = {
                                k: request[k]
                                for k in (
                                    "request_id",
                                    "operation",
                                    "round_id",
                                    "disposition",
                                    "reason_code",
                                    "task_id",
                                )
                            }
                        if request and request["operation"] in (
                            "start_round",
                            "abandon_round",
                        ):
                            opmeta = db.execute(
                                "SELECT phase,reason_code FROM round_metadata WHERE round_id=?",
                                (request["round_id"],),
                            ).fetchone()
                            if opmeta:
                                result["operation_result"] = dict(opmeta)
                        row = db.execute(
                            "SELECT * FROM tasks WHERE request_id=?", (request_id,)
                        ).fetchone()
                    elif task_id:
                        row = db.execute(
                            "SELECT * FROM tasks WHERE task_id=?", (task_id,)
                        ).fetchone()
                    elif active:
                        row = db.execute(
                            "SELECT * FROM tasks WHERE round_id=? ORDER BY rowid DESC LIMIT 1",
                            (active,),
                        ).fetchone()
                    else:
                        row = db.execute(
                            "SELECT * FROM tasks ORDER BY rowid DESC LIMIT 1"
                        ).fetchone()
                    result["task"] = task_views[row["task_id"]] if row else None
                    if row and not result["request"] and (request_id or task_id):
                        result["request"] = self._disposition(
                            row["request_id"],
                            "retry_save" if row["retry_of"] else "finish_and_save",
                            row["round_id"],
                            "accepted",
                            task_id=row["task_id"],
                        )
                    if active:
                        meta = db.execute(
                            "SELECT * FROM round_metadata WHERE round_id=?", (active,)
                        ).fetchone()
                        latest = db.execute(
                            "SELECT * FROM tasks WHERE round_id=? ORDER BY rowid DESC LIMIT 1",
                            (active,),
                        ).fetchone()
                        used = db.execute(
                            "SELECT count(*) FROM tasks WHERE round_id=? AND retry_of IS NOT NULL",
                            (active,),
                        ).fetchone()[0]
                        phase = meta["phase"] if meta else "unavailable"
                        reason = meta["reason_code"] if meta else "OWNER_RESTARTED"
                        latest_task = task_views[latest["task_id"]] if latest else None
                        if latest_task:
                            state_name = latest_task["state"]
                            if state_name in ("accepted", "running", "unknown"):
                                phase = "finalizing"
                                if state_name == "unknown":
                                    result["recovery_state"] = "unknown"
                            elif state_name == "failed":
                                phase = (
                                    "finished_unsaved"
                                    if self._can_retry(active)
                                    else "faulted"
                                )
                                reason = latest_task["reason_code"]
                        if phase == "mapping" and self.worker is not None:
                            process = getattr(self.worker, "process", None)
                            if process is not None and process.poll() is not None:
                                phase, reason = "faulted", "WORKER_EXITED"
                        result["active_round"] = {
                            "round_id": active,
                            "input_reference": meta["input_reference"]
                            if meta
                            else None,
                            "config_reference": meta["config_reference"]
                            if meta
                            else None,
                            "config_digest": meta["config_digest"] if meta else None,
                            "candidate_version": meta["candidate_version"]
                            if meta
                            else None,
                            "phase": phase,
                            "reason_code": reason,
                            "retry_limit": 2,
                            "retries_used": used,
                            "retries_remaining": 2 - used,
                        }
                        for item in db.execute(
                            "SELECT * FROM tasks WHERE round_id=?", (active,)
                        ):
                            result["files"].extend(file_views[item["task_id"]])
                    if row and (not active or row["round_id"] != active):
                        result["files"].extend(file_views[row["task_id"]])
                    current = self.store._current(db)
                    if current:
                        committed = db.execute(
                            "SELECT * FROM tasks WHERE task_id=?", (current["task_id"],)
                        ).fetchone()
                        entries = file_views[committed["task_id"]]
                        available = len(entries) == 4 and all(
                            e["state"] == "available" for e in entries
                        )
                        try:
                            manifest = json.loads(
                                (
                                    self.root
                                    / "bundles"
                                    / current["task_id"]
                                    / "manifest.json"
                                ).read_text()
                            )
                            available = (
                                available
                                and manifest["round_id"] == current["round_id"]
                                and manifest["task_id"] == current["task_id"]
                                and set(manifest["files"])
                                == {"map.pbstream", "map.pgm", "map.yaml"}
                            )
                        except (OSError, ValueError, KeyError, TypeError):
                            available = False
                        result["current"] = {
                            "map_id": current["task_id"],
                            "round_id": current["round_id"],
                            "task_id": current["task_id"],
                            "manifest_digest": current["manifest"],
                            "available": available,
                            "files": entries,
                        }
                    if (request_id or task_id) and not (result["request"] or row):
                        result["reason_code"] = "NOT_FOUND"
            except (OSError, sqlite3.Error, OutcomeUnknown) as exc:
                result.update(
                    recovery_state="unknown",
                    reason_code="RECOVERY_PENDING",
                    detail=str(exc),
                )
        if version != 1:
            result["reason_code"] = "UNSUPPORTED_VERSION"
        if request_id and task_id:
            result["reason_code"] = "INVALID_SELECTOR"
        # Selectors and invalid query arguments cannot advance authority.
        signature = (
            signature,
            result["recovery_state"],
            result["active_round"],
            result["current"],
            result.get("detail"),
        )
        if signature != self.authority_signature:
            self.revision += 1
            self.authority_signature = signature
        result["status_revision"] = self.revision
        return result

    def mutate(
        self, operation, version, request_id, expected_instance_id, round_id, parameters
    ):
        with self.guard:
            self.monitor()
            return self._mutate(
                operation,
                version,
                request_id,
                expected_instance_id,
                round_id,
                parameters,
            )

    def _mutate(
        self, operation, version, request_id, expected_instance_id, round_id, parameters
    ):
        payload = json.dumps(
            [operation, version, expected_instance_id, round_id, parameters],
            sort_keys=True,
        )
        response = self._disposition(request_id, operation, round_id, "rejected")

        def finish():
            result = self._query(1, request_id, None)
            result["request"] = response
            result["reason_code"] = response["reason_code"]
            return result

        if not self.store:
            response.update(disposition="unavailable", reason_code="RECOVERY_PENDING")
            return finish()
        if not canonical_uuid(request_id) or not canonical_uuid(round_id):
            response["reason_code"] = "INVALID_ID"
            return finish()
        # New instance never executes a request addressed to a replaced owner.
        action = None
        try:
            with self.store.transaction() as db:
                old = db.execute(
                    "SELECT * FROM requests WHERE request_id=?", (request_id,)
                ).fetchone()
                if old:
                    if expected_instance_id != self.instance_id:
                        response["reason_code"] = "STALE_INSTANCE"
                    elif old["payload"] != payload:
                        response["reason_code"] = "REQUEST_CONFLICT"
                    else:
                        response.update({k: old[k] for k in response})
                else:
                    active = db.execute("SELECT active_round FROM state").fetchone()[0]
                    latest = db.execute(
                        "SELECT * FROM tasks WHERE round_id=? ORDER BY rowid DESC LIMIT 1",
                        (round_id,),
                    ).fetchone()
                    meta = db.execute(
                        "SELECT * FROM round_metadata WHERE round_id=?", (round_id,)
                    ).fetchone()
                    used = db.execute(
                        "SELECT count(*) FROM tasks WHERE round_id=? AND retry_of IS NOT NULL",
                        (round_id,),
                    ).fetchone()[0]
                    task = self._task(db, latest)
                    reason = None
                    if db.execute(
                        "SELECT 1 FROM tasks WHERE request_id=? OR task_id=?",
                        (request_id, request_id),
                    ).fetchone():
                        reason = "REQUEST_CONFLICT"
                    elif expected_instance_id != self.instance_id:
                        reason = "STALE_INSTANCE"
                    elif version != 1:
                        reason = "UNSUPPORTED_VERSION"
                    elif not isinstance(parameters, dict):
                        reason = "INVALID_PARAMETERS"
                    elif operation == "start_round":
                        if (
                            active
                            or db.execute(
                                "SELECT 1 FROM rounds WHERE round_id=?", (round_id,)
                            ).fetchone()
                        ):
                            reason = "ROUND_CONFLICT"
                        elif (
                            parameters.get("config_reference") != "scan_only"
                            or not isinstance(parameters.get("input_reference"), str)
                            or not parameters.get("input_reference")
                        ):
                            reason = "INVALID_PARAMETERS"
                        else:
                            db.execute("INSERT INTO rounds VALUES(?)", (round_id,))
                            db.execute(
                                "INSERT INTO round_metadata VALUES(?,?,?,?,?,'starting',NULL)",
                                (
                                    round_id,
                                    parameters["input_reference"],
                                    "scan_only",
                                    self.config_digest,
                                    self.candidate_version,
                                ),
                            )
                            db.execute("UPDATE state SET active_round=?", (round_id,))
                            action = "start"
                    elif active != round_id:
                        reason = "ROUND_CONFLICT"
                    elif task and task["state"] in (
                        "accepted",
                        "running",
                        "unknown",
                        "reconciling",
                    ):
                        reason = "RECOVERY_PENDING"
                    elif operation == "abandon_round":
                        if not parameters.get("reason"):
                            reason = "INVALID_PARAMETERS"
                        elif meta and meta["phase"] == "starting":
                            reason = "ROUND_CONFLICT"
                        else:
                            db.execute("UPDATE state SET active_round=NULL")
                            db.execute(
                                "UPDATE tasks SET retryable=0 WHERE round_id=?",
                                (round_id,),
                            )
                            db.execute(
                                "UPDATE round_metadata SET phase='abandoned' WHERE round_id=?",
                                (round_id,),
                            )
                            action = "close"
                    elif operation in ("finish_and_save", "retry_save"):
                        stop = parameters.get("stop_ref")
                        retry_of = parameters.get("retry_of")
                        if (
                            not isinstance(stop, dict)
                            or stop.get("round_id") != round_id
                            or not all(
                                canonical_uuid(stop.get(k))
                                for k in ("motion_session_id", "command_id")
                            )
                            or not all(
                                stop.get(k)
                                for k in ("receipt_reference", "settled_reference")
                            )
                        ):
                            reason = "STOP_EVIDENCE_REQUIRED"
                        elif operation == "retry_save" and used >= 2:
                            reason = "RETRY_LIMIT_REACHED"
                        elif operation == "retry_save" and not (
                            task
                            and task["retryable"]
                            and retry_of == task["task_id"]
                            and latest["stop_id"] != stop["command_id"]
                        ):
                            reason = "NOT_RETRYABLE"
                        elif operation == "finish_and_save" and (
                            retry_of is not None
                            or latest
                            or not meta
                            or meta["phase"] != "mapping"
                            or (
                                getattr(self.worker, "process", None) is not None
                                and self.worker.process.poll() is not None
                            )
                        ):
                            reason = "ROUND_CONFLICT"
                        else:
                            new_id = str(uuid4())
                            db.execute(
                                "UPDATE tasks SET retryable=0 WHERE round_id=?",
                                (round_id,),
                            )
                            db.execute(
                                """INSERT INTO tasks(request_id,task_id,round_id,accepted_instance,stop_id,
                                        retry_of,state) VALUES(?,?,?,?,?,?,'accepted')""",
                                (
                                    request_id,
                                    new_id,
                                    round_id,
                                    self.instance_id,
                                    stop["command_id"],
                                    retry_of,
                                ),
                            )
                            response["task_id"] = new_id
                            action = "save"
                    else:
                        reason = "INVALID_OPERATION"
                    response.update(
                        reason_code=reason,
                        disposition="rejected"
                        if reason
                        else (
                            "accepted" if action in ("save", "start") else "executed"
                        ),
                    )
                    db.execute(
                        "INSERT INTO requests VALUES(?,?,?,?,?,?,?)",
                        (
                            request_id,
                            payload,
                            operation,
                            round_id,
                            response["disposition"],
                            reason,
                            response["task_id"],
                        ),
                    )
                    db.execute("UPDATE state SET revision=revision+1")
            if action == "start":
                self.store.pool.submit(self._start, round_id)
            elif action == "close":
                self.store.pool.submit(self._close_worker)
            elif action == "save":
                task_id = response["task_id"]
                future = self.store.pool.submit(self.store._execute, task_id, round_id)
                future.add_done_callback(
                    lambda f: self.store._worker_finished(task_id, f)
                )
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            response.update(
                disposition="unavailable",
                reason_code="RECOVERY_PENDING",
                detail=str(exc),
            )
        return finish()
