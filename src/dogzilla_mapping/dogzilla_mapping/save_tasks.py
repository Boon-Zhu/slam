"""B's local save coordinator. Request transport and motion ownership belong to D."""

from __future__ import annotations

import fcntl
import json
import sqlite3
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, final
from uuid import uuid4

from dogzilla_mapping.bundle import build_bundle, digest, sync


class OutcomeUnknown(Exception):
    """A worker or store operation returned without an authoritative outcome."""


@final
class SaveTasks:
    """One owner per store. Only a durable DB commit can publish a map."""

    def __init__(
        self,
        root: Path,
        write_source: Callable[[str], Path],
        *,
        can_retry: Callable[[str], bool] = lambda _: False,
        export: Callable[..., dict[str, Any]] = build_bundle,
        tolerate_current_damage: bool = False,
        on_bundle_ready: Callable[[Path], None] = lambda _: None,
    ):
        self.root = root
        self.write_source = write_source
        self.can_retry = can_retry
        self.export = export
        self.on_bundle_ready = on_bundle_ready
        self.instance_id = str(uuid4())
        root.mkdir(parents=True, exist_ok=True)
        self.owner = (root / "owner.lock").open("a+b")
        try:
            fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            ledger = root / "tasks.db"
            bundles = root / "bundles"
            if (
                bundles.exists() or (root / "rounds").exists()
            ) and not ledger.is_file():
                raise OutcomeUnknown("LEDGER_MISSING")
            new_store = not ledger.exists()
            self.db = sqlite3.connect(ledger, check_same_thread=False)
            if (
                not new_store
                and self.db.execute("PRAGMA application_id").fetchone()[0] != 1296126001
            ):
                raise OutcomeUnknown("LEDGER_INVALID")
            self.db.row_factory = sqlite3.Row
            self.lock = threading.RLock()
            self.worker_errors: dict[str, str] = {}
            self.db.execute("PRAGMA synchronous=FULL")
            if new_store:
                self.db.executescript(
                    """
                BEGIN IMMEDIATE;
                PRAGMA application_id=1296126001;
                CREATE TABLE state(
                    id INTEGER PRIMARY KEY CHECK(id=1), active_round TEXT, current_task TEXT,
                    revision INTEGER NOT NULL DEFAULT 0);
                INSERT OR IGNORE INTO state(id) VALUES(1);
                CREATE TABLE rounds(round_id TEXT PRIMARY KEY);
                CREATE TABLE tasks(
                    request_id TEXT PRIMARY KEY, task_id TEXT UNIQUE NOT NULL,
                    round_id TEXT NOT NULL, accepted_instance TEXT NOT NULL,
                    stop_id TEXT NOT NULL, retry_of TEXT, state TEXT NOT NULL,
                    reason TEXT, retryable INTEGER NOT NULL DEFAULT 0, manifest TEXT);
                COMMIT;
                """
                )
            bundles.mkdir(exist_ok=True)
            with self.transaction() as db:
                if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise sqlite3.DatabaseError("invalid save ledger")
                # The owner lock spans worker lifetime. With a consistent DB the
                # old executor cannot still publish, and publication and receipt
                # cannot be split. A partial bundle alone is never current.
                db.execute(
                    "UPDATE tasks SET state='failed', reason='OWNER_RESTARTED_UNPUBLISHED', retryable=0 "
                    "WHERE state IN ('accepted','running','unknown') AND NOT EXISTS ("
                    "SELECT 1 FROM state WHERE current_task=tasks.task_id)"
                )
                if "phase" not in {
                    row[1] for row in db.execute("PRAGMA table_info(tasks)")
                }:
                    db.execute(
                        "ALTER TABLE tasks ADD COLUMN phase TEXT NOT NULL DEFAULT 'finalizing'"
                    )
                db.execute(
                    "UPDATE tasks SET phase='publication' WHERE state='succeeded'"
                )
                self.orphan_round = db.execute(
                    "SELECT active_round FROM state"
                ).fetchone()[0]
                db.execute("UPDATE state SET revision=revision+1")
                current = self._current(db)
                if current:
                    if (
                        db.execute(
                            "SELECT state FROM tasks WHERE task_id=?",
                            (current["task_id"],),
                        ).fetchone()[0]
                        != "succeeded"
                    ):
                        raise OutcomeUnknown("CURRENT_TASK_UNCONFIRMED")
                    if not tolerate_current_damage:
                        self._verify_committed(current)
            sync(root)
            self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="map-save")
        except BaseException:
            if hasattr(self, "db"):
                self.db.close()
            self.owner.close()
            raise

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield self.db

    def __enter__(self) -> SaveTasks:
        return self

    def __exit__(self, *args: object) -> None:
        self.pool.shutdown(wait=True)
        self.db.close()
        self.owner.close()

    def start_round(self, round_id: str) -> None:
        if not round_id:
            raise ValueError("ROUND_REQUIRED")
        with self.transaction() as db:
            if db.execute("SELECT active_round FROM state").fetchone()[0] is not None:
                raise ValueError("ROUND_ACTIVE")
            db.execute("INSERT INTO rounds VALUES(?)", (round_id,))
            db.execute(
                "UPDATE state SET active_round=?, revision=revision+1", (round_id,)
            )

    def _current(self, db: sqlite3.Connection) -> dict[str, Any] | None:
        row = db.execute(
            "SELECT task_id,round_id,manifest FROM tasks JOIN state ON task_id=current_task"
        ).fetchone()
        if row:
            return dict(row)
        if db.execute("SELECT current_task FROM state").fetchone()[0] is not None:
            raise OutcomeUnknown("CURRENT_TASK_MISSING")
        return None

    def _verify_committed(self, item: dict[str, Any]) -> None:
        bundle = self.root / "bundles" / item["task_id"]
        manifest_path = bundle / "manifest.json"
        if digest(manifest_path) != item["manifest"]:
            raise OutcomeUnknown("COMMITTED_MANIFEST_MISMATCH")
        manifest = json.loads(manifest_path.read_text())
        if (
            manifest.get("round_id") != item["round_id"]
            or manifest.get("task_id") != item["task_id"]
            or set(manifest.get("files", {})) != {"map.pbstream", "map.pgm", "map.yaml"}
        ):
            raise OutcomeUnknown("COMMITTED_MANIFEST_MISMATCH")
        for name, expected in manifest["files"].items():
            if Path(name).name != name or digest(bundle / name) != expected:
                raise OutcomeUnknown("COMMITTED_ARTIFACT_MISMATCH")

    def _task(self, row: sqlite3.Row) -> dict[str, Any]:
        error = self.worker_errors.get(row["task_id"])
        if error and row["state"] in ("accepted", "running"):
            return {
                **dict(row),
                "instance_id": row["accepted_instance"],
                "state": "unknown",
                "reason": error,
                "retryable": False,
            }
        return {
            **dict(row),
            "instance_id": row["accepted_instance"],
            "retryable": bool(row["retryable"]) and self.can_retry(row["round_id"]),
        }

    def query(self, request_id: str | None = None) -> dict[str, Any]:
        with self.transaction() as db:
            state = db.execute("SELECT * FROM state").fetchone()
            row = db.execute(
                "SELECT * FROM tasks WHERE request_id=? OR task_id=? ORDER BY (request_id=?) DESC LIMIT 1",
                (request_id, request_id, request_id),
            ).fetchone()
            task = self._task(row) if row else None
            return {
                "instance_id": self.instance_id,
                "revision": state["revision"],
                "active_round": state["active_round"],
                "current": self._current(db),
                "task": task,
            }

    def accept(
        self,
        request_id: str,
        round_id: str,
        *,
        stop_id: str,
        retry_of: str | None = None,
    ) -> dict[str, Any]:
        if not all((request_id, round_id, stop_id)):
            raise ValueError("REQUEST_ROUND_AND_STOP_REQUIRED")
        with self.transaction() as db:
            if db.execute(
                "SELECT 1 FROM tasks WHERE task_id=?", (request_id,)
            ).fetchone():
                raise ValueError("ID_CONFLICT")
            old = db.execute(
                "SELECT * FROM tasks WHERE request_id=?", (request_id,)
            ).fetchone()
            if old:
                if (old["round_id"], old["stop_id"], old["retry_of"]) != (
                    round_id,
                    stop_id,
                    retry_of,
                ):
                    raise ValueError("ID_CONFLICT")
                return self._task(old)
            if db.execute("SELECT active_round FROM state").fetchone()[0] != round_id:
                raise ValueError("ROUND_MISMATCH")
            if round_id == self.orphan_round:
                raise ValueError("ROUND_SOURCE_LOST")
            last = db.execute(
                "SELECT * FROM tasks WHERE round_id=? ORDER BY rowid DESC LIMIT 1",
                (round_id,),
            ).fetchone()
            if (last or retry_of is not None) and not (
                last
                and last["task_id"] == retry_of
                and last["state"] == "failed"
                and last["retryable"]
                and last["stop_id"] != stop_id
                and self.can_retry(round_id)
            ):
                raise ValueError("RETRY_NOT_ALLOWED")
            if last:
                db.execute(
                    "UPDATE tasks SET retryable=0 WHERE task_id=?", (last["task_id"],)
                )
            task_id = str(uuid4())
            db.execute(
                "INSERT INTO tasks(request_id,task_id,round_id,accepted_instance,stop_id,"
                "retry_of,state) VALUES(?,?,?,?,?,?,'accepted')",
                (request_id, task_id, round_id, self.instance_id, stop_id, retry_of),
            )
            db.execute("UPDATE state SET revision=revision+1")
            accepted = self._task(
                db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            )
        try:
            future = self.pool.submit(self._execute, task_id, round_id)
        except RuntimeError as exc:
            with self.lock:
                self.worker_errors[task_id] = str(exc)
            raise OutcomeUnknown("accepted task could not be scheduled") from exc
        future.add_done_callback(lambda f: self._worker_finished(task_id, f))
        return accepted

    def _worker_finished(self, task_id: str, future: Future[None]) -> None:
        # A ledger write itself can fail (disk full or an uncertain commit).
        # Read the durable row first on every query. A still-running row from
        # this finished worker cannot be presented as ongoing execution.
        error = future.exception()
        if error is not None:
            with self.lock:
                self.worker_errors[task_id] = str(error)
                try:
                    with self.transaction() as db:
                        db.execute("UPDATE state SET revision=revision+1")
                except sqlite3.Error:
                    pass

    def set_phase(self, task_id: str, phase: str) -> None:
        with self.transaction() as db:
            db.execute("UPDATE tasks SET phase=? WHERE task_id=?", (phase, task_id))
            db.execute("UPDATE state SET revision=revision+1")

    def _execute(self, task_id: str, round_id: str) -> None:
        with self.transaction() as db:
            db.execute("UPDATE tasks SET state='running' WHERE task_id=?", (task_id,))
            db.execute("UPDATE state SET revision=revision+1")
        bundle = self.root / "bundles" / task_id
        try:
            source = self.write_source(round_id)
            self.set_phase(task_id, "raster_export")
            if self.export is build_bundle:
                build_bundle(
                    source,
                    bundle,
                    round_id=round_id,
                    task_id=task_id,
                    stage=lambda phase: self.set_phase(task_id, phase),
                )
            else:
                self.export(source, bundle, round_id=round_id, task_id=task_id)
            # Finish data verification on the save worker, before the atomic
            # publication becomes visible to query callbacks.
            self.on_bundle_ready(bundle)
            self.set_phase(task_id, "publication")
            checksum = digest(bundle / "manifest.json")
        except Exception as exc:  # noqa: BLE001 -- isolate and record worker failures
            unknown = isinstance(exc, OutcomeUnknown)
            retryable = not unknown and self.can_retry(round_id)
            with self.transaction() as db:
                db.execute(
                    "UPDATE tasks SET state=?,reason=?,retryable=? WHERE task_id=?",
                    ("unknown" if unknown else "failed", str(exc), retryable, task_id),
                )
                db.execute("UPDATE state SET revision=revision+1")
            return
        # One atomic transaction binds the durable bundle, historical receipt,
        # active round and current map. Loss of a caller response cannot split them.
        with self.transaction() as db:
            db.execute(
                "UPDATE tasks SET state='succeeded',manifest=? WHERE task_id=?",
                (checksum, task_id),
            )
            db.execute(
                "UPDATE state SET current_task=?,active_round=NULL,revision=revision+1",
                (task_id,),
            )

    def abandon(self, round_id: str) -> None:
        with self.transaction() as db:
            if db.execute("SELECT active_round FROM state").fetchone()[0] != round_id:
                raise ValueError("ROUND_MISMATCH")
            last = db.execute(
                "SELECT state FROM tasks WHERE round_id=? ORDER BY rowid DESC LIMIT 1",
                (round_id,),
            ).fetchone()
            if not (
                last
                and last[0] == "failed"
                or not last
                and round_id == self.orphan_round
            ):
                raise ValueError("ABANDON_NOT_ALLOWED")
            db.execute("UPDATE tasks SET retryable=0 WHERE round_id=?", (round_id,))
            db.execute("UPDATE state SET active_round=NULL,revision=revision+1")
