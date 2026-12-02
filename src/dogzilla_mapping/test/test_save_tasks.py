import json
import time
from pathlib import Path
from threading import Event

import pytest
from dogzilla_mapping.bundle import digest
from dogzilla_mapping.save_tasks import OutcomeUnknown, SaveTasks


def export_fixture(native, directory, *, round_id, task_id):
    directory.mkdir()
    files = {}
    for name in ("map.pbstream", "map.pgm", "map.yaml"):
        (directory / name).write_text(name)
        files[name] = digest(directory / name)
    manifest = {"round_id": round_id, "task_id": task_id, "files": files}
    (directory / "manifest.json").write_text(json.dumps(manifest))
    return manifest


def test_accept_survives_client_and_repeated_requests_publish_once(tmp_path):
    frozen = Event()
    continue_write = Event()
    executions = []

    def write_source(round_id: str) -> Path:
        executions.append(round_id)
        frozen.set()
        assert continue_write.wait(5)
        return tmp_path / "frozen.pbstream"

    # The Cartographer boundary has a real end-to-end test. Here the gated
    # exporter makes acceptance, duplicate requests and interleaving observable.
    with SaveTasks(tmp_path / "store", write_source, export=export_fixture) as tasks:
        tasks.start_round("round-a")
        first = tasks.accept("req-a", "round-a", stop_id="stop-a")
        assert first["state"] == "accepted"
        assert frozen.wait(5)
        assert (
            tasks.accept("req-a", "round-a", stop_id="stop-a")["task_id"]
            == first["task_id"]
        )
        with pytest.raises(ValueError, match="ID_CONFLICT"):
            tasks.accept("req-a", "round-a", stop_id="different")
        assert tasks.query("req-a")["current"] is None
        continue_write.set()
    with SaveTasks(
        tmp_path / "store", write_source, export=export_fixture
    ) as recovered:
        history = recovered.query("req-a")
        assert history["task"]["state"] == "succeeded"
        assert history["current"]["task_id"] == first["task_id"]
        assert history["active_round"] is None
        assert history["instance_id"] != first["instance_id"]
        assert executions == ["round-a"]


def wait_for_result(tasks, identifier):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        task = tasks.query(identifier)["task"]
        if task and task["state"] not in ("accepted", "running"):
            return task
        time.sleep(0.01)
    pytest.fail("save did not reach a terminal state")


def test_retry_and_stale_receipts_are_scoped_to_original_round(tmp_path):
    attempts = []
    finished = Event()

    def source(round_id):
        attempts.append(round_id)
        if len(attempts) == 1:
            raise OSError("frozen write failed")
        return tmp_path / "frozen.pbstream"

    def export(native, directory, *, round_id, task_id):
        result = export_fixture(native, directory, round_id=round_id, task_id=task_id)
        finished.set()
        return result

    with SaveTasks(
        tmp_path / "store", source, can_retry=lambda r: True, export=export
    ) as tasks:
        tasks.start_round("first")
        original = tasks.accept("req", "first", stop_id="stop")
        failed = wait_for_result(tasks, original["task_id"])
        assert (failed["state"], failed["retryable"]) == ("failed", True)
        with pytest.raises(ValueError, match="RETRY_NOT_ALLOWED"):
            tasks.accept("req-2", "first", stop_id="stop", retry_of=failed["task_id"])
        second = tasks.accept(
            "req-2", "first", stop_id="new-stop", retry_of=failed["task_id"]
        )
        assert wait_for_result(tasks, second["task_id"])["state"] == "succeeded"
        assert finished.is_set()
        assert tasks.query("req")["task"]["state"] == "failed"
        assert not tasks.query("req")["task"]["retryable"]
        assert tasks.query("req-2")["current"]["task_id"] == second["task_id"]
        tasks.start_round("next")
        assert tasks.query("req-2")["task"]["state"] == "succeeded"
        assert attempts == ["first", "first"]


def test_ambiguous_worker_result_preserves_old_map_and_blocks_new_round(tmp_path):
    def write(round_id):
        if round_id == "second":
            raise OutcomeUnknown("freeze response lost")
        return tmp_path / "source"

    with SaveTasks(tmp_path, write, export=export_fixture) as tasks:
        tasks.start_round("first")
        first = tasks.accept("s1", "first", stop_id="one")
        wait_for_result(tasks, "s1")
        tasks.start_round("second")
        uncertain = tasks.accept("s2", "second", stop_id="two")
        assert wait_for_result(tasks, "s2")["state"] == "unknown"
        with pytest.raises(ValueError, match="RETRY_NOT_ALLOWED"):
            tasks.accept("s3", "second", stop_id="three", retry_of=uncertain["task_id"])
        with pytest.raises(ValueError, match="ABANDON_NOT_ALLOWED"):
            tasks.abandon("second")
        assert tasks.query("s2")["current"]["task_id"] == first["task_id"]
    with SaveTasks(tmp_path, write, export=export_fixture) as recovered:
        result = recovered.query("s2")
        assert result["task"]["state"] == "failed"
        assert result["task"]["reason"] == "OWNER_RESTARTED_UNPUBLISHED"
        assert not result["task"]["retryable"]
        assert result["current"]["task_id"] == first["task_id"]
        assert result["active_round"] == "second"
        recovered.abandon("second")
        recovered.start_round("third")
    (tmp_path / "bundles" / first["task_id"] / "map.pgm").write_bytes(b"truncated")
    with pytest.raises(OutcomeUnknown, match="COMMITTED_ARTIFACT"):
        SaveTasks(tmp_path, write, export=export_fixture)


def test_missing_ledger_never_initializes_over_committed_bundles(tmp_path):
    def source(round_id):
        return tmp_path / "frozen"

    with SaveTasks(tmp_path, source, export=export_fixture) as tasks:
        tasks.start_round("round")
        tasks.accept("req", "round", stop_id="stop")
        assert wait_for_result(tasks, "req")["state"] == "succeeded"
    (tmp_path / "tasks.db").rename(tmp_path / "unavailable.db")
    with pytest.raises(OutcomeUnknown, match="LEDGER_MISSING"):
        SaveTasks(tmp_path, source)
    assert not (tmp_path / "tasks.db").exists()


def test_worker_commit_failure_is_queryable_as_unknown(tmp_path):
    import sqlite3

    frozen = Event()
    release = Event()

    def source(round_id):
        frozen.set()
        assert release.wait(5)
        return tmp_path / "source"

    with SaveTasks(tmp_path, source, export=export_fixture) as tasks:
        tasks.start_round("r")
        tasks.accept("q", "r", stop_id="stop")
        assert frozen.wait(5)
        with sqlite3.connect(tmp_path / "tasks.db") as other:
            other.execute(
                "CREATE TRIGGER fail_receipt BEFORE UPDATE OF current_task ON state "
                "BEGIN SELECT RAISE(ABORT,'injected commit failure'); END"
            )
        release.set()
        assert wait_for_result(tasks, "q")["state"] == "unknown"
        assert tasks.query()["current"] is None
        with pytest.raises(ValueError, match="ABANDON_NOT_ALLOWED"):
            tasks.abandon("r")

    with SaveTasks(tmp_path, source, export=export_fixture) as recovered:
        snapshot = recovered.query("q")
        assert snapshot["current"] is None
        assert snapshot["task"]["state"] == "failed"
        assert snapshot["task"]["reason"] == "OWNER_RESTARTED_UNPUBLISHED"


def test_interrupted_owner_preserves_publication_boundary(tmp_path):
    import os
    import signal
    import subprocess
    import sys

    def source(round_id):
        return tmp_path / "source"

    # A process using the real ledger stops halfway through its own export.
    # The accepted response is intentionally lost to the observer.
    code = """
from pathlib import Path
from threading import Event
from dogzilla_mapping.save_tasks import SaveTasks
import sys
root = Path(sys.argv[1])
def source(round_id):
    (root / 'writing').touch()
    Event().wait()
with SaveTasks(root, source) as tasks:
    tasks.start_round('interrupted')
    tasks.accept('lost-request', 'interrupted', stop_id='stop')
"""
    with SaveTasks(tmp_path, source, export=export_fixture) as tasks:
        tasks.start_round("earlier")
        first = tasks.accept("ok", "earlier", stop_id="old")
        wait_for_result(tasks, "ok")
    proc = subprocess.Popen([sys.executable, "-c", code, str(tmp_path)])
    try:
        deadline = time.monotonic() + 5
        while not (tmp_path / "writing").exists():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.01)
    finally:
        if proc.poll() is None:
            os.kill(proc.pid, signal.SIGKILL)
        proc.wait()
    with SaveTasks(tmp_path, source, export=export_fixture) as recovered:
        state = recovered.query("lost-request")
        assert state["task"]["state"] == "failed"
        assert not state["task"]["retryable"]
        assert state["current"]["task_id"] == first["task_id"]
        recovered.abandon("interrupted")
        recovered.start_round("next")


def test_reopened_round_without_save_requires_explicit_abandon(tmp_path):
    def source(round_id):
        return tmp_path / "source"

    with SaveTasks(tmp_path, source, export=export_fixture) as tasks:
        tasks.start_round("saved")
        first = tasks.accept("saved-task", "saved", stop_id="one")
        wait_for_result(tasks, "saved-task")
        tasks.start_round("lost")
        with pytest.raises(ValueError, match="ABANDON_NOT_ALLOWED"):
            tasks.abandon("lost")
    with SaveTasks(tmp_path, source, export=export_fixture) as tasks:
        assert tasks.query()["active_round"] == "lost"
        with pytest.raises(ValueError, match="ROUND_ACTIVE"):
            tasks.start_round("new")
        tasks.abandon("lost")
        tasks.start_round("new")
        assert tasks.query()["current"]["task_id"] == first["task_id"]
