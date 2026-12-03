"""Operator options derived solely from the authoritative B snapshot."""

from .link import Record


def save_failure_options(
    snapshot: Record | None, available: bool, pending: bool
) -> Record:
    snapshot = snapshot or {}
    active = snapshot.get("active_round") or {}
    task = snapshot.get("task") or {}
    remaining = active.get("retries_remaining")
    known = (
        available
        and not pending
        and snapshot.get("recovery_state") == "ready"
        and active.get("round_id")
        and active.get("round_id") == task.get("round_id")
        and task.get("state") == "failed"
        and active.get("phase") in ("finished_unsaved", "faulted", "unavailable")
    )
    retry = bool(
        known
        and active.get("phase") == "finished_unsaved"
        and task.get("retryable") is True
        and type(remaining) is int
        and remaining > 0
    )
    exhausted = bool(
        known
        and remaining == 0
        and task.get("not_retryable_reason") == "RETRY_LIMIT_REACHED"
    )
    return {
        "retry_allowed": retry,
        "move_allowed": retry or exhausted,
        "transfer_allowed": bool(known),
        "retries_remaining": remaining,
        "reason": task.get("not_retryable_reason") if known else None,
    }
