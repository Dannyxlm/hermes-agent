"""One durable receipt per identified prompt: claimed once, kept apart per sender and profile, never overwritten late."""

from __future__ import annotations

import pytest

from persistence.authority.runtime import SubmissionKey
from persistence.conversation.sessions import NewSession
from persistence.core.identity import SessionId

KEY = SubmissionKey("principal-a", "default", "sub-1")


def _fields(**changes):
    return {"session_id": "chat", "lineage_root_id": "chat", "content_digest": "digest-1", "staged_op_ids": ["op-1"],
            "state": "accepting", "writer_boot_id": "boot-1", **changes}


def test_one_claim_wins_and_a_retry_reads_it(backend, scope_a, scope_b):
    runtime = backend.open(scope_a).runtime
    first, created = runtime.claim_submission(KEY, _fields())
    assert created and first["state"] == "accepting" and first["staged_op_ids"] == ["op-1"]
    again, created = runtime.claim_submission(KEY, _fields(writer_boot_id="boot-2", content_digest="digest-2"))
    assert not created and again == first
    # Another sender or another profile's store shares nothing with it.
    assert runtime.claim_submission(KEY._replace(principal="principal-b"), _fields())[1]
    assert backend.open(scope_b).runtime.submission(KEY) is None


def test_update_applies_only_from_an_expected_state_and_writer(backend, scope_a):
    runtime = backend.open(scope_a).runtime
    assert runtime.update_submission(KEY, {"state": "accepted"}, expected=("accepting",)) is None
    runtime.claim_submission(KEY, _fields())
    other = runtime.update_submission(KEY, {"state": "accepted"}, expected=("accepting",), writer_boot_id="boot-2")
    assert other["state"] == "accepting"
    done = runtime.update_submission(KEY, {"state": "accepted", "result": {"status": "streaming"}, "user_message_id": 7},
                                     expected=("accepting",), writer_boot_id="boot-1")
    assert (done["state"], done["result"], done["user_message_id"]) == ("accepted", {"status": "streaming"}, 7)
    late = runtime.update_submission(KEY, {"state": "interrupted"}, expected=("accepting", "forwarded"))
    assert late == done == runtime.submission(KEY)


@pytest.mark.parametrize("state", ["accepting", "forwarded"])
def test_a_released_or_refused_claim_can_be_sent_again(backend, scope_a, state):
    runtime = backend.open(scope_a).runtime
    runtime.claim_submission(KEY, _fields(state=state))
    assert not runtime.release_submission(KEY, writer_boot_id="boot-2")
    assert runtime.release_submission(KEY, writer_boot_id="boot-1") and runtime.submission(KEY) is None
    runtime.claim_submission(KEY, _fields())
    runtime.update_submission(KEY, {"state": "refused", "result": {"error": {"code": 4009}}}, expected=("accepting",))
    assert not runtime.claim_submission(KEY, _fields(content_digest="digest-2"))[1]
    fresh, created = runtime.claim_submission(KEY, _fields(writer_boot_id="boot-2"))
    assert created and (fresh["state"], fresh["result"], fresh["writer_boot_id"]) == ("accepting", None, "boot-2")
    # Only an unfinished claim can be released: an accepted prompt keeps its receipt.
    runtime.update_submission(KEY, {"state": "accepted"}, expected=("accepting",))
    assert not runtime.release_submission(KEY, writer_boot_id="boot-2")


def test_an_admission_is_found_from_the_compressed_conversation(backend, scope_a):
    store = backend.open(scope_a)
    store.sessions.create(NewSession(session_id="chat", source="contract"))
    epoch = store.runtime.begin_epoch(instance_id="owner")
    admitted, _ = store.admissions.admit(epoch=epoch, principal_id="p", session_id="chat", request_id="sub-1",
                                         payload={"text": "hello"})
    store.sessions.end(SessionId("chat"), "compression")
    store.sessions.create(NewSession(session_id="chat-2", source="contract", parent_session_id="chat"))
    find = store.admissions.find_in_lineage
    assert store.admissions.find(principal_id="p", session_id="chat-2", request_id="sub-1") is None
    assert find(principal_id="p", session_id="chat-2", request_id="sub-1").admission_id == admitted.admission_id
    assert find(principal_id="other", session_id="chat-2", request_id="sub-1") is None
    assert find(principal_id="p", session_id="unknown", request_id="sub-1") is None
