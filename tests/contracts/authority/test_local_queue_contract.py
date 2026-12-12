"""Receipt loss during a restart must never cause automatic replay."""

import pytest


def _queued():
    return {"session_id": "local-one", "input_id": "job-one", "status": "queued", "outcome": None}


@pytest.mark.parametrize("dispatched", [False, True])
def test_lost_runtime_disposition_survives_and_stays_in_scope(backend, scope_a, scope_b, dispatched):
    runtime = backend.open(scope_a).runtime
    receipt = _queued()
    runtime.accept_local_receipt(receipt)
    if dispatched:
        runtime.settle_local_receipt({**receipt, "status": "transferred"})
    assert backend.open(scope_b).runtime.reconcile_local_receipts("local-one", lambda _: "lost") == []
    [lost] = runtime.reconcile_local_receipts("local-one", lambda _: "lost")
    assert lost["status"] == ("unknown" if dispatched else "terminal")
    assert lost["outcome"] == (None if dispatched else "cancelled")
    assert runtime.reconcile_local_receipts("local-one", lambda _: "live") == [lost]


def test_terminal_receipt_wins_and_uncertain_projection_is_ephemeral(backend, scope_a):
    runtime = backend.open(scope_a).runtime
    receipt = _queued()
    runtime.accept_local_receipt(receipt)
    assert runtime.reconcile_local_receipts("local-one", lambda _: "unsettled")[0]["status"] == "unknown"
    assert runtime.reconcile_local_receipts("local-one", lambda _: "live") == [receipt]
    done = dict(receipt, status="terminal", outcome="completed")
    assert runtime.settle_local_receipt(done) == done
    assert runtime.settle_local_receipt(dict(receipt, status="transferred")) == done
    assert runtime.blocking_ledger_entry("local-one") == (None, None)


def test_maintenance_stamps_only_its_own_profile(backend, scope_a, scope_b):
    store = backend.open(scope_a)
    assert store.maintenance.prune_expired_state_meta(now=1001.0) == {
        "admission_results_deleted": 0, "local_policies_deleted": 0,
    }
    assert store.state_meta.get("last_state_meta_ttl_prune") == "1001.0"
    assert backend.open(scope_b).state_meta.get("last_state_meta_ttl_prune") is None
