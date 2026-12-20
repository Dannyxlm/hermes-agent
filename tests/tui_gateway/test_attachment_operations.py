"""Identified attachment writes cannot leak into another surface's implicit next turn."""

import base64
import contextlib
import io
import os
import shutil
import subprocess
import threading
import types
from pathlib import Path

import pytest

from persistence.authority.vocabulary import CRON_PRINCIPAL_ID
from tui_gateway import server


@pytest.fixture
def session(tmp_path, monkeypatch):
    record = {"profile_home": str(tmp_path), "session_key": "conversation",
              "cwd": str(tmp_path), "attached_images": [], "running": False,
              "history": [], "history_lock": threading.RLock(), "transport": None}
    monkeypatch.setattr(server, "_sessions", {"live": record})
    monkeypatch.setattr(server, "_start_agent_build", lambda *_: None)
    return record


def call(name, **params):
    return server.handle_request({"id": "request", "method": name,
                                  "params": {"session_id": "live", **params}})


def upload(operation_id="image-operation", data=b"image bytes"):
    return call("image.attach_bytes", operation_id=operation_id, filename="shot.png",
                content_base64=base64.b64encode(data).decode())


def test_lost_reply_retry_returns_same_image_without_implicit_queue(session):
    first = upload()
    assert "error" not in first, first
    second = upload()
    assert second == first
    assert Path(first["result"]["path"]).read_bytes() == b"image bytes"
    assert session["attached_images"] == []
    status = call("attachment.operation.status", operation_id="image-operation")["result"]
    assert status["state"] == "staged"
    assert status["image_paths"] == [first["result"]["path"]]


def test_real_pdf_pages_survive_runtime_recreation_and_detach_without_other_images(session):
    if shutil.which("pdftoppm") is None:
        pytest.skip("Poppler is required for real PDF acceptance")
    from PIL import Image
    pdf = io.BytesIO()
    Image.new("RGB", (48, 48), "red").save(
        pdf, "PDF", save_all=True, append_images=[Image.new("RGB", (48, 48), "blue")])
    params = {"operation_id": "real-pdf", "filename": "two-pages.pdf",
              "content_base64": base64.b64encode(pdf.getvalue()).decode()}
    result = call("pdf.attach", **params)
    assert "error" not in result, result
    pages = result["result"]["pages"]
    assert [page["page"] for page in pages] == [1, 2]
    paths = [Path(page["path"]) for page in pages]
    assert all(path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n") for path in paths)
    assert call("pdf.attach", **params) == result
    desktop = Path(session["profile_home"]) / "desktop.png"
    desktop.write_bytes(b"other surface's original")
    server._sessions["live"] = {**session, "attached_images": [str(desktop)]}
    status = call("attachment.operation.status", operation_id="real-pdf")["result"]
    assert status["state"] == "staged"
    assert status["image_paths"] == [str(path) for path in paths]
    assert call("attachment.operation.detach", operation_id="real-pdf")["result"]["state"] == "detached"
    assert all(not path.exists() for path in paths)
    assert desktop.read_bytes() == b"other surface's original"
    assert server._sessions["live"]["attached_images"] == [str(desktop)]


def test_cleanup_tombstone_fences_delayed_upload_and_other_queue(session):
    session["attached_images"] = ["desktop-image"]
    detached = call("attachment.operation.detach", operation_id="cancelled")
    assert "error" not in detached, detached
    assert detached["result"]["state"] == "detached"
    assert upload("cancelled")["error"]["code"] == 4020
    assert session["attached_images"] == ["desktop-image"]


def test_explicit_empty_busy_selection_cannot_consume_desktop_queue(session, monkeypatch):
    session.update(running=True, agent=types.SimpleNamespace(), attached_images=["desktop-image"])
    monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "queue")
    monkeypatch.setattr(server, "_persist_queued_user_row", lambda *_: None)
    result = server._handle_busy_submit("request", "live", session, "mobile text", None,
                                        queued=True, image_paths=[])
    assert result["result"]["status"] == "queued"
    assert session["attached_images"] == ["desktop-image"]
    assert session["queued_prompt"]["image_paths"] == []


def test_explicit_selection_is_a_declared_shared_wire_contract():
    from tui_gateway.contracts import METHODS
    for name, scope in (("prompt.submit", {"session_id": "live"}),
                        ("mobile.submit", {"session_id": "live", "profile": "ava",
                                           "canonical_root_id": "root"})):
        model = METHODS[name].params.model_validate({**scope, "text": "hello", "image_paths": [],
                                                   "attachment_operation_ids": []})
        assert model.image_paths == []


def test_partial_pdf_is_durable_and_cleanup_owns_only_its_pages(session, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _: "/test/pdftoppm")

    def render(argv, **_):
        for page in (1, 2):
            Path(f"{argv[-1]}-{page}.png").write_bytes(f"page {page}".encode())
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", render)
    real_open = os.open

    def fail_second_page(path, *args, **kwargs):
        if Path(path).name == "image-1.png":
            raise OSError("interrupted PDF write")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", fail_second_page)
    params = {"operation_id": "pdf-operation", "content_base64": base64.b64encode(b"%PDF-test").decode()}
    result = call("pdf.attach", **params)
    assert result["error"]["code"] == 5027
    # Recreate the runtime record: nothing from the staging process is needed for reconciliation.
    server._sessions["live"] = {**session, "attached_images": ["desktop-image"]}
    status = call("attachment.operation.status", operation_id="pdf-operation")["result"]
    assert status["state"] == "partial"
    assert status["completed_images"] == 1
    assert Path(status["image_paths"][0]).read_bytes() == b"page 1"
    assert call("pdf.attach", **params)["error"]["code"] == 4020
    assert call("attachment.operation.detach", operation_id="pdf-operation")["result"]["state"] == "detached"
    assert all(not Path(path).exists() for path in status["image_paths"])
    assert server._sessions["live"]["attached_images"] == ["desktop-image"]


def test_failed_intent_persistence_writes_no_image_bytes(session, monkeypatch):
    from tui_gateway.attachment_operations import AttachmentOperations

    def fail(*_):
        raise OSError("intent disk full")

    monkeypatch.setattr(AttachmentOperations, "write", fail)
    assert upload()["error"]["code"] == 5027
    assert list(Path(session["profile_home"]).rglob("*.png")) == []
    assert session["attached_images"] == []


def test_operations_cannot_be_read_or_cancelled_from_another_conversation(session):
    result = upload()["result"]
    server._sessions["live"] = {**session, "session_key": "different-conversation"}
    status = call("attachment.operation.status", operation_id="image-operation")["result"]
    assert status["state"] == "missing"
    assert call("attachment.operation.detach", operation_id="image-operation")["result"]["state"] == "detached"
    assert Path(result["path"]).read_bytes() == b"image bytes"
    server._sessions["live"] = session
    assert call("attachment.operation.status", operation_id="image-operation")["result"]["state"] == "staged"


def test_foreign_transport_and_profile_cannot_access_operations(session, monkeypatch, tmp_path):
    upload()
    monkeypatch.setattr(server, "current_transport", lambda: object())
    monkeypatch.setattr(server, "_session_transport_contains", lambda *_: False)
    for name in ("attachment.operation.status", "attachment.operation.detach"):
        assert call(name, operation_id="image-operation")["error"]["code"] == 4017
    assert upload("another")["error"]["code"] == 4017
    monkeypatch.setattr(server, "current_transport", lambda: None)
    monkeypatch.setattr(server, "_profile_home", lambda *_: tmp_path / "other-profile")
    assert call("attachment.operation.status", operation_id="image-operation", profile="other")["error"]["code"] == 4017


def test_changed_bytes_cannot_reuse_an_operation_identity(session):
    first = upload()["result"]
    assert upload(data=b"different bytes")["error"]["code"] == 4020
    assert Path(first["path"]).read_bytes() == b"image bytes"


def _busy_queue(session, monkeypatch):
    session.update(running=True, agent=types.SimpleNamespace(), attached_images=["desktop-image"])
    monkeypatch.setattr(server, "_ensure_active_session_slot", lambda *_: None)
    monkeypatch.setattr(server, "_reattach_refusal", lambda *_: None)
    monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "queue")
    monkeypatch.setattr(server, "_persist_queued_user_row", lambda *_: None)


def test_busy_dispatch_selects_only_own_operations_and_receipt_is_durable(session, monkeypatch):
    staged = upload()["result"]
    _busy_queue(session, monkeypatch)
    response = call("prompt.submit", text="inspect", image_paths=[],
                    attachment_operation_ids=["image-operation"], queued=True)
    assert response["result"]["status"] == "queued"
    assert session["queued_prompt"]["image_paths"] == [staged["path"]]
    assert session["attached_images"] == ["desktop-image"]
    server._sessions["live"] = {**session}
    status = call("attachment.operation.status", operation_id="image-operation")["result"]
    assert status["state"] == "submitted"
    assert status["submission_result"]["status"] == "queued"
    assert call("attachment.operation.detach", operation_id="image-operation")["error"]["code"] == 4020
    assert call("prompt.submit", text="retry", attachment_operation_ids=["image-operation"])["error"]["code"] == 4020


def test_explicit_paths_cannot_read_arbitrary_gateway_files(session, tmp_path):
    path = tmp_path / "private.png"
    path.write_bytes(b"private")
    response = call("prompt.submit", text="inspect", image_paths=[str(path)])
    assert response["error"]["code"] == 4017
    assert session["running"] is False


def test_staging_lock_blocks_cleanup_but_process_recreation_allows_it(session):
    from tui_gateway.attachment_operations import AttachmentOperations
    store = server._attachment_operation_store(session, {"session_id": "live"})
    with store.locked("active-pdf"):
        store.write("active-pdf", {"operation_id": "active-pdf", "state": "staging", "image_paths": []})
        assert call("attachment.operation.detach", operation_id="active-pdf")["error"]["code"] == 4020
    # The OS releases this lock on process death; the next store can reconcile the persisted intent.
    recreated = AttachmentOperations(server._session_images_dir(session), "conversation")
    assert recreated.detach("active-pdf")["state"] == "detached"


def test_failed_detach_keeps_debt_and_can_reconcile_without_other_operations(session, monkeypatch):
    first = upload("first")["result"]
    other = upload("other")["result"]
    real_unlink = Path.unlink

    def interrupted(path, *args, **kwargs):
        if str(path) == first["path"]:
            raise OSError("detach interrupted")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", interrupted)
    assert call("attachment.operation.detach", operation_id="first")["error"]["code"] == 5027
    assert call("attachment.operation.status", operation_id="first")["result"]["state"] == "detaching"
    assert Path(other["path"]).read_bytes() == b"image bytes"
    monkeypatch.setattr(Path, "unlink", real_unlink)
    assert call("attachment.operation.detach", operation_id="first")["result"]["state"] == "detached"
    assert Path(other["path"]).exists()


def test_selection_preserves_composer_order_and_explicit_empty_on_drain(session, monkeypatch):
    first = upload("z-first")["result"]
    second = upload("a-second")["result"]
    store = server._attachment_operation_store(session, {"session_id": "live"})
    with store.selection(["z-first", "a-second"]) as receipts:
        assert [r["image_paths"][0] for r in receipts] == [first["path"], second["path"]]
    session.update(queued_prompt={"text": "no images", "image_paths": [], "transport": None},
                   agent=types.SimpleNamespace(), attached_images=["desktop-image"])
    dispatched = []
    monkeypatch.setattr(server, "_run_prompt_submit", lambda *args, **kwargs: dispatched.append(kwargs))
    monkeypatch.setattr(server, "_session_uses_compute_host", lambda *_: False)
    assert server._drain_queued_prompt("request", "live", session) is True
    assert dispatched[0]["image_paths"] == []
    assert session["attached_images"] == ["desktop-image"]


def _attachment_scope(session):
    from persistence_assembly import profile_scope

    return profile_scope(home=Path(session["profile_home"]))


def _compression_segments(session, *, root_owner=None, child_owner=None, root_profile=None):
    from persistence import SessionId
    from persistence.conversation.sessions import NewSession, SessionLineageKind
    from persistence_assembly import open_persistence

    root, child = SessionId("conversation"), SessionId("continuation")
    with open_persistence(_attachment_scope(session)) as store:
        store.sessions.create(NewSession(root, "desktop", user_id=root_owner, profile_name=root_profile))
        store.sessions.end(root, "compression")
        store.sessions.create(NewSession(child, "desktop", parent_session_id=root, user_id=child_owner))
        store.sessions.end(child, "compression")
        store.sessions.create(NewSession(SessionId("tip"), "desktop", parent_session_id=child))
        store.sessions.create(NewSession(SessionId("sibling"), "desktop", parent_session_id=root))
        store.sessions.end(SessionId("sibling"), "ws_orphan_reap")
        for kind in (SessionLineageKind.BRANCH, SessionLineageKind.DELEGATE, SessionLineageKind.RESET):
            store.sessions.create(NewSession(SessionId(kind.value), "desktop", parent_session_id=root,
                                             lineage_kind=kind))


def _legacy_operations(session, key):
    """The old server addressed a single directory, even on a continuation."""
    from tui_gateway.attachment_operations import AttachmentOperations

    return AttachmentOperations(Path(session["profile_home"]) / "images", key)


def _legacy_stage(session, key, operation_id="image-operation"):
    import hashlib

    store = _legacy_operations(session, key)
    data = b"image bytes"
    # Pin the pre-upgrade fingerprint independently from the current RPC.
    result = store.stage(operation_id, hashlib.sha256(data + b'["image", ".png"]').hexdigest(),
                         [(data, ".png")], lambda paths: {"path": paths[0], "attached": True})
    return store, result


@pytest.mark.parametrize("legacy_key", ["continuation", "tip"])
@pytest.mark.parametrize("state", ["staged", "dispatching", "submitted"])
def test_upgrade_keeps_the_exact_segment_receipt_and_dispatch_fence(session, legacy_key, state):
    _compression_segments(session)
    session["session_key"] = "tip"
    old, staged = _legacy_stage(session, legacy_key)
    if state != "staged":
        with old.selection(["image-operation"]) as receipts:
            old.dispatch(receipts)
            if state == "submitted":
                old.accepted(receipts, {"status": "streaming"})
    status = call("attachment.operation.status", operation_id="image-operation")["result"]
    assert status["state"] == state
    assert status["image_paths"] == [staged["path"]]
    if state == "staged":
        assert upload()["result"] == staged
        assert call("attachment.operation.detach", operation_id="image-operation")["result"]["state"] == "detached"
        assert old.read("image-operation")["state"] == "detached"
    else:
        assert upload()["error"]["code"] == 4020
        assert call("attachment.operation.detach", operation_id="image-operation")["error"]["code"] == 4020
        assert call("prompt.submit", text="retry", attachment_operation_ids=["image-operation"])["error"]["code"] == 4020
        assert old.read("image-operation")["state"] == state
        assert Path(staged["path"]).read_bytes() == b"image bytes"
    assert _legacy_operations(session, "conversation").read("image-operation")["state"] == "missing"


def test_upgrade_resolves_a_mixed_selection_per_operation_and_writes_new_receipts_at_root(session, monkeypatch):
    _compression_segments(session)
    session["session_key"] = "tip"
    old, staged = _legacy_stage(session, "continuation", "old")
    fresh = upload("fresh")["result"]
    root = _legacy_operations(session, "conversation")
    _busy_queue(session, monkeypatch)
    response = call("prompt.submit", text="inspect", attachment_operation_ids=["old", "fresh"], queued=True)
    assert response["result"]["status"] == "queued"
    assert session["queued_prompt"]["image_paths"] == [staged["path"], fresh["path"]]
    assert old.read("old")["state"] == root.read("fresh")["state"] == "submitted"
    assert old.read("fresh")["state"] == root.read("old")["state"] == "missing"


@pytest.mark.parametrize("other", ["conversation", "continuation"])
def test_upgrade_rejects_ambiguous_receipts_without_mutation(session, other):
    _compression_segments(session)
    session["session_key"] = "tip"
    original = [_legacy_stage(session, key) for key in ("tip", other)]
    assert upload()["error"]["code"] == 4020
    for method in ("attachment.operation.status", "attachment.operation.detach"):
        assert call(method, operation_id="image-operation")["error"]["code"] == 4020
    assert call("prompt.submit", text="retry", attachment_operation_ids=["image-operation"])["error"]["code"] == 4020
    for store, result in original:
        assert store.read("image-operation")["state"] == "staged"
        assert Path(result["path"]).read_bytes() == b"image bytes"


def test_upgrade_respects_a_legacy_writer_before_it_stores_intent(session):
    _compression_segments(session)
    session["session_key"] = "tip"
    with _legacy_operations(session, "continuation").locked("image-operation"):
        assert upload()["error"]["code"] == 4020
    assert _legacy_operations(session, "conversation").read("image-operation")["state"] == "missing"


def test_upgrade_never_searches_siblings_or_descendants(session):
    _compression_segments(session)
    _legacy_stage(session, "sibling", "sibling-upload")
    _legacy_stage(session, "tip", "tip-upload")
    for key, op in [("tip", "sibling-upload"), ("continuation", "tip-upload"), ("sibling", "tip-upload")]:
        session["session_key"] = key
        assert call("attachment.operation.status", operation_id=op)["result"]["state"] == "missing"


@pytest.mark.parametrize(("changes", "subject"), [
    ({"root_profile": "foreign"}, None),
    ({"root_owner": "user-a", "child_owner": "user-b"}, None),
    ({"root_owner": "user-a", "child_owner": "user-a"}, "user-b"),
])
def test_upgrade_rejects_foreign_receipt_ownership(session, changes, subject):
    _compression_segments(session, **changes)
    session.update(session_key="continuation", auth_user_id=subject)
    old, result = _legacy_stage(session, "conversation")
    assert call("attachment.operation.status", operation_id="image-operation")["error"]["code"] == 4017
    assert upload()["error"]["code"] == 4017
    assert old.read("image-operation")["state"] == "staged"
    assert Path(result["path"]).read_bytes() == b"image bytes"


def test_receipt_scope_follows_compression_root_but_not_forks(session):
    _compression_segments(session)
    first = upload()["result"]
    session["session_key"] = "continuation"
    status = call("attachment.operation.status", operation_id="image-operation")["result"]
    assert status["state"] == "staged"
    assert status["image_paths"] == [first["path"]]
    for key in ("branch", "delegate", "reset", "sibling"):
        session["session_key"] = key
        branch = call("attachment.operation.status", operation_id="image-operation")["result"]
        assert branch["state"] == "missing"
        assert branch["image_paths"] == []


def test_receipt_for_a_lazy_session_keeps_its_key_before_the_first_write(session):
    from persistence import SessionId
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence

    scope = _attachment_scope(session)
    with open_persistence(scope) as store:
        store.sessions.create(NewSession(SessionId("other"), "desktop"))
    first = upload()["result"]
    with open_persistence(scope) as store:
        store.sessions.create(NewSession(SessionId(session["session_key"]), "desktop"))
    status = call("attachment.operation.status", operation_id="image-operation")["result"]
    assert status["state"] == "staged"
    assert status["image_paths"] == [first["path"]]


@pytest.mark.parametrize("key", ["image_paths", "attachment_operation_ids"])
@pytest.mark.parametrize("value", ["", False, 0, {}])
def test_malformed_selection_is_rejected_before_submit(session, key, value):
    assert call("prompt.submit", text="should not send", **{key: value})["error"]["code"] == 4017
    assert session["running"] is False


def test_runtime_replacement_during_selection_cannot_dispatch_old_files(session, monkeypatch):
    from tui_gateway.attachment_operations import AttachmentOperations
    upload()
    selection = AttachmentOperations.selection

    @contextlib.contextmanager
    def replace_runtime(store, operations):
        with selection(store, operations) as receipts:
            server._sessions["live"] = {**session, "session_key": "new-owner", "attached_images": []}
            yield receipts

    monkeypatch.setattr(AttachmentOperations, "selection", replace_runtime)
    response = call("prompt.submit", text="old owner", attachment_operation_ids=["image-operation"])
    assert response["error"]["code"] == 4001
    assert server._sessions["live"]["running"] is False
    server._sessions["live"] = session
    assert call("attachment.operation.status", operation_id="image-operation")["result"]["state"] == "staged"





def _launch_profile_is(monkeypatch, home):
    """``_profile_home`` answers None for the launch profile; admission must treat that as home."""
    monkeypatch.setattr(server, "_hermes_home", Path(home))
    monkeypatch.setattr("hermes_cli.profiles.get_profile_dir", lambda _name: Path(home))
    assert server._profile_home("default") is None


def test_launch_profile_owns_its_own_attachment_operations(session, monkeypatch):
    # Phone clients send profile="default" on every identified upload and every prompt.
    _launch_profile_is(monkeypatch, session["profile_home"])
    staged = upload()
    assert "error" not in staged, staged
    again = call("image.attach_bytes", profile="default", operation_id="image-operation", filename="shot.png",
                 content_base64=base64.b64encode(b"image bytes").decode())
    assert again == staged
    status = call("attachment.operation.status", profile="default", operation_id="image-operation")
    assert status["result"]["state"] == "staged", status

    submitted = []
    monkeypatch.setattr(server, "_submit_selected_attachments",
                        lambda rid, *a: submitted.append(a[-1]) or server._ok(rid, {"status": "streaming"}))
    response = call("prompt.submit", profile="default", text="hello", image_paths=[], attachment_operation_ids=[])
    assert response["result"]["status"] == "streaming", response
    assert submitted == [[]]
    assert call("attachment.operation.detach", profile="default",
                operation_id="image-operation")["result"]["state"] == "detached"


def test_launch_profile_cannot_claim_a_secondary_profile_session(session, monkeypatch, tmp_path):
    launch = tmp_path / "launch"
    launch.mkdir()
    _launch_profile_is(monkeypatch, launch)
    response = call("prompt.submit", profile="default", text="wrong owner", attachment_operation_ids=[])
    assert response["error"]["code"] == 4017
    assert "does not own this session" in response["error"]["message"]
    assert session["running"] is False


# A cron run's chat is stamped with the automation principal; the owner replying to it from the
# phone is a different subject by construction. Only the host owner, as the peer submitting NOW,
# may answer it (the iOS cron-reply 4017).

_HOST_LOGIN = {"user_id": "owner", "provider": "basic"}
_OWNER_REFUSAL = "attachment operation session owner changed"


class Peer:
    """A socket whose WS upgrade minted *identity* (None: stdio or a bare legacy token)."""

    def __init__(self, identity):
        self.auth_identity = identity

    def write(self, frame):
        return True

    def close(self):
        pass


@pytest.fixture
def submitting_peer(session):
    """The live record a host login opened; ``submit_from(peer)`` binds the peer making the next
    RPC, as the WebSocket dispatcher does (None binds no peer at all)."""
    from gateway.owner_identity import host_owner_subject
    from tui_gateway.transport import bind_transport, reset_transport

    host = Peer(_HOST_LOGIN)
    session.update(transport=host, auth_user_id=host_owner_subject())
    tokens = []

    def submit_from(peer):
        tokens.append(bind_transport(peer))
        return peer

    submit_from(host)
    yield submit_from
    for token in reversed(tokens):
        reset_transport(token)


@pytest.fixture
def idle_dispatch(session, monkeypatch):
    """An idle submit admits for real; only the agent thread, slot lease and row write are stubbed."""
    started = []
    monkeypatch.setattr("agent.memory_provider.spawn_context_thread",
                        lambda **kwargs: started.append(kwargs) or types.SimpleNamespace(start=lambda: None))
    for name in ("_ensure_active_session_slot", "_reattach_refusal", "_persist_session_row_for_submit"):
        monkeypatch.setattr(server, name, lambda *_, **__: None)
    monkeypatch.setattr(server, "_session_uses_compute_host", lambda *_: False)
    monkeypatch.setattr(server, "_load_cfg", dict)
    session.update(agent=types.SimpleNamespace(), history_version=0, cols=80)
    return started


def _lineage(session, *segments):
    """Persist the live record's compression lineage, root first: ``(created_source, source, user_id)``
    per segment. A ``source`` other than the creator is the local peer stamp's relabel."""
    from persistence import SessionId
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence
    from tests.persistence_sqlite.core._fork_store import SessionDB as RawSessionDB

    ids = ["conversation", "continuation"][:len(segments)]
    with open_persistence(_attachment_scope(session)) as store:
        for index, (sid, (created, _source, user_id)) in enumerate(zip(ids, segments)):
            if index:
                store.sessions.end(SessionId(ids[index - 1]), "compression")
            store.sessions.create(NewSession(SessionId(sid), created, user_id=user_id,
                                             parent_session_id=SessionId(ids[index - 1]) if index else None))
    with RawSessionDB(db_path=Path(session["profile_home"]) / "state.db") as db:
        for sid, (created, source, _user_id) in zip(ids, segments):
            if source != created:
                db.connection.execute("UPDATE sessions SET source = ? WHERE id = ?", (source, sid))
    session["session_key"] = ids[-1]


def _enter(entry):
    """Each RPC that admits an attachment operation for the session."""
    if entry == "submit":
        return call("prompt.submit", text="reply", image_paths=[], attachment_operation_ids=[])
    return upload()


def _refused_as_owner_change(response):
    assert response["error"]["code"] == 4017, response
    assert response["error"]["message"] == _OWNER_REFUSAL


@pytest.mark.parametrize("lineage", [
    [("cron", "cron")],
    [("cron", "cron"), ("cron", "cron")],
    [("cron", "local")],
], ids=["cron-run", "compressed-cron-run", "cron-started-owner-chat"])
@pytest.mark.parametrize("selection", ["plain", "operation"])
def test_host_owner_answers_a_cron_owned_session(session, submitting_peer, idle_dispatch, lineage, selection):
    _lineage(session, *[(created, source, CRON_PRINCIPAL_ID) for created, source in lineage])
    session["attached_images"] = ["desktop-image"]
    operations = []
    if selection == "operation":
        staged = upload()
        assert "result" in staged, staged
        operations = ["image-operation"]
    response = call("prompt.submit", text="reply", image_paths=[], attachment_operation_ids=operations)
    assert response["result"]["status"] == "streaming", response
    assert len(idle_dispatch) == 1
    assert session["attached_images"] == ["desktop-image"]
    if operations:
        status = call("attachment.operation.status", operation_id="image-operation")["result"]
        assert status["state"] == "submitted"
        assert status["image_paths"] == [staged["result"]["path"]]


@pytest.mark.parametrize(("created", "source", "user_id"), [
    ("cron", "cron", "uid:999999"),
    ("desktop", "desktop", CRON_PRINCIPAL_ID),
], ids=["cron-row-a-person-owns", "person-chat-stamped-cron-owner"])
@pytest.mark.parametrize("entry", ["submit", "upload"])
def test_cron_exception_needs_the_automation_owner_on_a_cron_row(session, submitting_peer, created, source,
                                                                user_id, entry):
    _lineage(session, (created, source, user_id))
    _refused_as_owner_change(_enter(entry))
    assert session["running"] is False


@pytest.mark.parametrize("identity", [
    "no-peer",
    None,
    {"user_id": "server-internal", "provider": "server-internal"},
    {"user_id": "uid:999999", "provider": "local", "profile_id": "p", "instance_id": "i", "capabilities": []},
    {"user_id": "owner", "provider": "not-a-login"},
], ids=["no-peer", "no-identity", "server-internal", "other-os-user", "non-login-provider"])
@pytest.mark.parametrize("entry", ["submit", "upload"])
def test_only_a_host_peer_submitting_now_answers_a_cron_session(session, submitting_peer, identity, entry):
    _lineage(session, ("cron", "cron", CRON_PRINCIPAL_ID))
    if identity == "no-peer":
        submitting_peer(None)
    else:
        # A second window on the host-created record: attached, but not the host owner.
        second = Peer(identity)
        assert server._attach_session_transport(session, second)
        submitting_peer(second)
    _refused_as_owner_change(_enter(entry))
    assert session["running"] is False
