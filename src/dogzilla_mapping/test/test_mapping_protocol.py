from uuid import uuid4

from dogzilla_mapping.protocol import MappingProtocol


def uid():
    return str(uuid4())


def test_rejected_request_stays_rejected_after_round_changes(tmp_path):
    with MappingProtocol(tmp_path, lambda _: None, config_digest="fixture") as b:
        round_id, request_id = uid(), uid()
        params = {"reason": "test"}
        result = b.mutate(
            "abandon_round", 1, request_id, b.instance_id, round_id, params
        )
        assert result["request"]["disposition"] == "rejected"
        b.mutate(
            "start_round",
            1,
            uid(),
            b.instance_id,
            round_id,
            {"input_reference": "capture", "config_reference": "scan_only"},
        )
        repeated = b.mutate(
            "abandon_round", 1, request_id, b.instance_id, round_id, params
        )
        assert repeated["request"] == result["request"]


def wait(b, request_id, condition):
    import time

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        snapshot = b.query(request_id=request_id)
        if condition(snapshot):
            return snapshot
        time.sleep(0.01)
    raise AssertionError("condition not met")


def test_save_retry_budget_and_historical_receipts(tmp_path):
    from test_save_tasks import export_fixture

    class Worker:
        def __init__(self, round_id):
            self.round_id = round_id

        def close(self):
            pass

        def write_source(self, round_id):
            raise OSError("write failed")

        def can_retry(self, round_id):
            return round_id == self.round_id

    with MappingProtocol(
        tmp_path, Worker, config_digest="fixture", export=export_fixture
    ) as b:
        rid = uid()
        started = b.mutate(
            "start_round",
            1,
            uid(),
            b.instance_id,
            rid,
            {"input_reference": "capture", "config_reference": "scan_only"},
        )
        assert started["request"]["disposition"] == "accepted"
        wait(b, None, lambda s: s["active_round"]["phase"] == "mapping")
        previous = None
        for attempt in range(3):
            request = uid()
            params = {
                "stop_ref": {
                    "round_id": rid,
                    "motion_session_id": uid(),
                    "command_id": uid(),
                    "receipt_reference": "axes",
                    "settled_reference": "observed",
                }
            }
            operation = "finish_and_save" if not previous else "retry_save"
            if previous:
                params["retry_of"] = previous
            receipt = b.mutate(operation, 1, request, b.instance_id, rid, params)
            assert receipt["request"]["disposition"] == "accepted"
            failed = wait(b, request, lambda s: s["task"]["state"] == "failed")
            assert failed["active_round"]["retries_remaining"] == 2 - attempt
            assert failed["task"]["retryable"] == (attempt < 2)
            assert (
                b.mutate(operation, 1, request, b.instance_id, rid, params)["request"]
                == receipt["request"]
            )
            previous = failed["task"]["task_id"]
        params["retry_of"] = previous
        result = b.mutate("retry_save", 1, uid(), b.instance_id, rid, params)
        assert result["request"]["reason_code"] == "RETRY_LIMIT_REACHED"
        old_instance = b.instance_id
    with MappingProtocol(tmp_path, Worker, config_digest="fixture") as b:
        state = b.query(task_id=previous)
        assert state["task"]["state"] == "failed"
        assert state["active_round"]["retries_remaining"] == 0
        assert (
            b.mutate("abandon_round", 1, uid(), old_instance, rid, {"reason": "done"})[
                "request"
            ]["reason_code"]
            == "STALE_INSTANCE"
        )
        assert (
            b.mutate("abandon_round", 1, uid(), b.instance_id, rid, {"reason": "done"})[
                "request"
            ]["disposition"]
            == "executed"
        )


def test_known_history_survives_damage_and_missing_ledger_is_diagnostic(
    tmp_path, monkeypatch
):
    from threading import Event

    from test_save_tasks import export_fixture

    from dogzilla_mapping import protocol

    class Worker:
        def __init__(self, _):
            pass

        def write_source(self, _):
            return tmp_path / "source"

        def can_retry(self, _):
            return False

        def close(self):
            pass

    with MappingProtocol(
        tmp_path, Worker, config_digest="fixture", export=export_fixture
    ) as b:
        rid, request = uid(), uid()
        b.mutate(
            "start_round",
            1,
            uid(),
            b.instance_id,
            rid,
            {"input_reference": "capture", "config_reference": "scan_only"},
        )
        wait(b, None, lambda s: s["active_round"]["phase"] == "mapping")
        b.mutate(
            "finish_and_save",
            1,
            request,
            b.instance_id,
            rid,
            {
                "stop_ref": {
                    "round_id": rid,
                    "motion_session_id": uid(),
                    "command_id": uid(),
                    "receipt_reference": "axes",
                    "settled_reference": "observed",
                }
            },
        )
        state = wait(b, request, lambda s: s["task"]["state"] == "succeeded")
        task = state["task"]["task_id"]
        before = b.query()
        damaged = tmp_path / "bundles" / task / "map.pgm"
        damaged.write_text("damaged")
        entered, release = Event(), Event()
        actual_digest = protocol.digest

        def delayed_digest(path):
            if path == damaged:
                entered.set()
                assert release.wait(2), "query blocked on checksum worker"
            return actual_digest(path)

        monkeypatch.setattr(protocol, "digest", delayed_digest)
        try:
            after = b.query(task_id=task)
            assert after["status_revision"] > before["status_revision"]
            assert entered.wait(2)
            assert not after["current"]["available"]
            assert after["current"]["files"][1]["state"] == "verifying"
            assert after["current"]["files"][1]["reference"] is None
            assert b.query()["status_revision"] == after["status_revision"]
        finally:
            release.set()
        state = wait(
            b, request, lambda s: s["current"]["files"][1]["state"] == "damaged"
        )
        assert state["status_revision"] > after["status_revision"]
    with MappingProtocol(tmp_path, Worker, config_digest="fixture") as b:
        state = wait(
            b, request, lambda s: s["current"]["files"][1]["state"] == "damaged"
        )
        assert state["task"]["state"] == "succeeded"
        assert not state["current"]["available"]
    (tmp_path / "tasks.db").rename(tmp_path / "lost.db")
    with MappingProtocol(tmp_path, Worker, config_digest="fixture") as b:
        assert b.query(request_id=request)["recovery_state"] == "unknown"
        assert b.query(request_id=request)["reason_code"] == "RECOVERY_PENDING"


def test_runtime_input_fault_stays_latched_until_explicit_round_retirement(tmp_path):
    fault = None

    class Worker:
        def __init__(self, _):
            pass

        def close(self):
            pass

    with MappingProtocol(
        tmp_path, Worker, config_digest="fixture", input_fault=lambda: fault
    ) as b:
        rid = uid()
        b.mutate(
            "start_round",
            1,
            uid(),
            b.instance_id,
            rid,
            {"input_reference": "capture", "config_reference": "scan_only"},
        )
        wait(b, None, lambda s: s["active_round"]["phase"] == "mapping")
        fault = "SCAN_INPUT_TIMEOUT"
        assert b.query()["active_round"]["phase"] == "faulted"
        fault = None
        snapshot = b.query()
        assert snapshot["active_round"]["reason_code"] == "SCAN_INPUT_TIMEOUT"
        assert (
            b.mutate(
                "abandon_round",
                1,
                uid(),
                b.instance_id,
                rid,
                {"reason": "confirmed fault"},
            )["request"]["disposition"]
            == "executed"
        )


def test_query_revision_is_shared_and_changes_only_with_authority(tmp_path):
    with MappingProtocol(tmp_path, lambda _: None, config_digest="fixture") as b:
        first = b.query()
        assert b.query(request_id=uid())["status_revision"] == first["status_revision"]
        request = uid()
        b.mutate("abandon_round", 1, request, b.instance_id, uid(), {"reason": "test"})
        after = b.query()
        assert after["status_revision"] > first["status_revision"]
        selected = b.query(request_id=request)
        assert selected["status_revision"] == after["status_revision"]
        assert selected["request"]["disposition"] == "rejected"


def test_lost_request_table_does_not_reuse_continuity(tmp_path):
    import sqlite3

    with MappingProtocol(tmp_path, lambda _: None, config_digest="fixture") as b:
        request = uid()
        b.mutate("abandon_round", 1, request, b.instance_id, uid(), {"reason": "test"})
        assert b.query(request_id=request)["request"]["disposition"] == "rejected"
    with sqlite3.connect(tmp_path / "tasks.db") as db:
        db.execute("DROP TABLE requests")
    with MappingProtocol(tmp_path, lambda _: None, config_digest="fixture") as b:
        assert b.query(request_id=request)["recovery_state"] == "unknown"
        assert b.query(request_id=request)["reason_code"] == "RECOVERY_PENDING"
