from dogzilla_operator.save_failure import save_failure_options


def snapshot(remaining=2, state="failed", retryable=True):
    return {
        "recovery_state": "ready",
        "active_round": {
            "round_id": "round",
            "phase": "finished_unsaved",
            "retry_limit": 2,
            "retries_used": 2 - remaining,
            "retries_remaining": remaining,
        },
        "task": {
            "round_id": "round",
            "state": state,
            "retryable": retryable,
            "not_retryable_reason": None if retryable else "RETRY_LIMIT_REACHED",
        },
    }


def test_retry_options_follow_b_remaining_budget():
    options = save_failure_options(snapshot(), True, False)
    assert options["retry_allowed"]
    assert options["move_allowed"]
    assert options["transfer_allowed"]
    assert options["retries_remaining"] == 2


def test_exhaustion_only_unlocks_after_terminal_failure():
    for state in ("accepted", "running", "unknown", "reconciling"):
        options = save_failure_options(snapshot(0, state, False), True, False)
        assert not options["retry_allowed"]
        assert not options["move_allowed"]
        assert not options["transfer_allowed"]
        assert options["retries_remaining"] == 0
    options = save_failure_options(snapshot(0, "failed", False), True, False)
    assert not options["retry_allowed"]
    assert options["move_allowed"]
    assert options["transfer_allowed"]
    assert options["reason"] == "RETRY_LIMIT_REACHED"


def test_unavailable_or_pending_is_not_a_confirmed_failure():
    for available, pending in ((False, False), (True, True)):
        options = save_failure_options(snapshot(), available, pending)
        assert not options["move_allowed"]
        assert not options["retry_allowed"]
        assert not options["transfer_allowed"]


def test_lost_frozen_source_can_transfer_but_not_infer_motion_permission():
    peer = snapshot(1, "failed", False)
    peer["task"]["not_retryable_reason"] = "FROZEN_SOURCE_UNAVAILABLE"
    options = save_failure_options(peer, True, False)
    assert options["transfer_allowed"]
    assert not options["retry_allowed"]
    assert not options["move_allowed"]
