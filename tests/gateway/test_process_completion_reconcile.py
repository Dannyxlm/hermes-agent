"""Contract tests for safe cross-home process-completion duplicate reconciliation."""
from __future__ import annotations

import json
import queue
from pathlib import Path

import pytest

from gateway.session_authorities import owner_scope
from tests.gateway import test_process_completion_durability as durability
from tools.process_registry_delivery import (
    PARKED_CROSS_HOME_REASON,
    restore_process_completions,
    result_path,
)

finish, gateway, recover, state = (
    durability.finish,
    durability.gateway,
    durability.recover,
    durability.state,
)


def _write_cross_home_copy(source_authority, dest_authority, event: dict, *, status: str = "pending") -> tuple[Path, dict]:
    """Copy a receipt JSON from *source_authority* into *dest_authority* with dest's _process_result_home."""
    with owner_scope(source_authority):
        src_path = result_path(event["session_id"])
        record = json.loads(src_path.read_text(encoding="utf-8"))
    with owner_scope(dest_authority):
        dst_home = str(Path(dest_authority.profile_id).resolve())
        dst_event = {**record["notification"]["event"], "_process_result_home": dst_home}
        dst_record = {
            **record,
            "notification": {
                **record["notification"],
                "status": status,
                "admission_id": None,
                "reason": None,
                "event": dst_event,
            },
        }
        dst_path = result_path(event["session_id"])
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        dst_path.write_text(json.dumps(dst_record), encoding="utf-8")
        return dst_path, dst_event


@pytest.mark.asyncio
async def test_proven_cross_home_duplicate_reconciles_with_zero_retries(gateway):
    """When secondary (e.g. Matisse) already holds an admitted FIFO receipt matching producer + route,
    a duplicate pending copy in primary (default) reconciles cleanly to admitted with zero retries."""
    primary, secondary = gateway.primary, gateway.secondary
    sec_session = gateway.create(secondary, gateway.connect(secondary), "sec-dup", "gui")
    await gateway.watch(secondary, sec_session.session_id)

    sec_event = finish(gateway, secondary, sec_session.session_id, process="proc_matisse_dup")
    # Deliver cleanly in secondary so secondary's receipt is admitted with reason='fifo_accepted'.
    sec_q = queue.Queue()
    sec_q.put(dict(sec_event, _process_completion_recovery=True))
    await gateway.runner._drain_watch_notifications(sec_q)
    await gateway.settled(secondary, sec_session.session_id, 1)

    sec_state = state(secondary, sec_event)
    assert sec_state["status"] == "admitted"
    assert sec_state["reason"] == "fifo_accepted"
    assert sec_state["admission_id"]
    turns_before = len(gateway.turns)

    # Plant a stale pending duplicate copy in primary (default) pointing at secondary's route.
    copy_path, copy_event = _write_cross_home_copy(secondary, primary, sec_event, status="pending")
    assert copy_path.exists()

    # Drain the duplicate copy through recovery -> reconciles cleanly, queue empty, zero extra turns!
    dup_q = queue.Queue()
    dup_q.put(dict(copy_event, _process_completion_recovery=True))
    await gateway.runner._drain_watch_notifications(dup_q)

    assert dup_q.empty(), "proven duplicate should settle with zero subsequent retries"
    assert len(gateway.turns) == turns_before, "duplicate must never cause a second or cross-profile turn"
    assert copy_path.exists(), "receipt file must be reconciled in place, not deleted"
    copy_state = state(primary, copy_event)
    assert copy_state["status"] == "admitted"
    assert copy_state["admission_id"] == sec_state["admission_id"]
    assert copy_state["reason"] == "cross_home_duplicate_reconciled"

    # Subsequent recovery scan in primary offers nothing.
    rescan_q = queue.Queue()
    with owner_scope(primary):
        assert restore_process_completions(rescan_q) == 0


@pytest.mark.asyncio
async def test_ambiguous_unadmitted_cross_home_mismatch_parks_visibly_without_delivery_or_deletion(gateway):
    """When secondary has NOT admitted a matching FIFO receipt (e.g., pending / missing / mismatched
    producer), a cross-home copy in primary parks visibly as unknown/cross_home_mismatch_parked
    without hot replay, deletion, or cross-profile delivery."""
    primary, secondary = gateway.primary, gateway.secondary
    sec_session = gateway.create(secondary, gateway.connect(secondary), "sec-ambig", "gui")
    await gateway.watch(secondary, sec_session.session_id)

    sec_event = finish(gateway, secondary, sec_session.session_id, process="proc_ambig_copy")
    # Secondary's receipt is STILL pending (NOT admitted!).
    assert state(secondary, sec_event)["status"] == "pending"

    copy_path, copy_event = _write_cross_home_copy(secondary, primary, sec_event, status="pending")
    turns_before = len(gateway.turns)

    ambig_q = queue.Queue()
    ambig_q.put(dict(copy_event, _process_completion_recovery=True))
    await gateway.runner._drain_watch_notifications(ambig_q)

    assert ambig_q.empty(), "ambiguous cross-home copy must park rather than hot-replay"
    assert len(gateway.turns) == turns_before, "ambiguous mismatch must never deliver across profiles"
    assert copy_path.exists(), "ambiguous receipt file must NEVER be deleted"

    copy_state = state(primary, copy_event)
    assert copy_state["status"] == "unknown"
    assert copy_state["reason"] == PARKED_CROSS_HOME_REASON
    # Secondary's own pending receipt remains completely untouched!
    assert state(secondary, sec_event)["status"] == "pending"

    # Orphan sweep / restart recovery in primary must NOT hot-replay the parked mismatch!
    rescan_q = queue.Queue()
    with owner_scope(primary):
        assert restore_process_completions(rescan_q) == 0
    assert rescan_q.empty()


@pytest.mark.asyncio
async def test_producer_mismatch_cross_home_copy_refuses_reconcile_and_parks(gateway):
    """Even when secondary has an admitted receipt for the same proc id, a copy with a DIFFERENT
    producer started_at is NOT an exact duplicate and must park rather than falsely reconcile."""
    primary, secondary = gateway.primary, gateway.secondary
    sec_session = gateway.create(secondary, gateway.connect(secondary), "sec-mismatch", "gui")
    await gateway.watch(secondary, sec_session.session_id)

    sec_event = finish(gateway, secondary, sec_session.session_id, process="proc_epoch_diff")
    sec_q = queue.Queue()
    sec_q.put(dict(sec_event, _process_completion_recovery=True))
    await gateway.runner._drain_watch_notifications(sec_q)
    await gateway.settled(secondary, sec_session.session_id, 1)
    assert state(secondary, sec_event)["status"] == "admitted"

    # Plant a cross-home copy with a DIFFERENT started_at epoch -> not an exact producer match!
    copy_path, copy_event = _write_cross_home_copy(secondary, primary, sec_event, status="pending")
    with owner_scope(primary):
        rec = json.loads(copy_path.read_text(encoding="utf-8"))
        different_epoch = (rec["notification"]["event"].get("started_at") or 0) + 999.0
        rec["notification"]["identity"] = ["completion", sec_event["session_id"], different_epoch]
        rec["notification"]["event"]["started_at"] = different_epoch
        copy_path.write_text(json.dumps(rec), encoding="utf-8")
        copy_event = rec["notification"]["event"]

    mismatch_q = queue.Queue()
    mismatch_q.put(dict(copy_event, _process_completion_recovery=True))
    await gateway.runner._drain_watch_notifications(mismatch_q)

    assert mismatch_q.empty()
    assert copy_path.exists()
    copy_state = state(primary, copy_event)
    assert copy_state["status"] == "unknown"
    assert copy_state["reason"] == PARKED_CROSS_HOME_REASON
