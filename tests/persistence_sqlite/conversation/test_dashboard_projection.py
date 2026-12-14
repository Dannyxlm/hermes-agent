"""Scoped dashboard reads preserve listing filters and distinguish read ownership from access."""

from persistence.conversation.sessions import SessionCountQuery, SessionQuery, SessionWindow
from tests.fixtures.storage_seed import seed_messages, seed_session


def test_listing_projection_pages_before_hydration_and_counts_exclude_threads(backend, scope_a):
    store = backend.open(scope_a)
    owner = store.sessions.store_owner() or "default"
    for sid in ("chat", "thread", "archived"):
        seed_session(store, sid, "desktop", title=sid, archived=sid == "archived")
        seed_messages(store, sid, {"role": "user", "content": sid + " preview"})
    store.sessions.record_launch("thread:one", kind="lane", launcher_profile=owner,
                                 launcher_session_id="chat", child_profile=owner)
    store.sessions.bind_launch("thread:one", child_session_id="thread")
    query = SessionQuery(sources=("desktop",))
    window = SessionWindow(limit=1)
    selected = store.sessions.listing_rows(query, window, selection_only=True, exclude_threads=True)
    assert [r["id"] for r in selected] == ["chat"]
    hydrated = store.sessions.hydrate_listing(selected, compact_rows=True)
    assert [(r["id"], r["preview"]) for r in hydrated] == [("chat", "chat preview")]
    assert "system_prompt" not in hydrated[0]
    assert store.sessions.listing_rows(query, window, root_ids=[]) == []
    counts = SessionCountQuery(sources=("desktop",), exclude_children=True)
    assert store.sessions.listing_counts(counts, exclude_threads=True) == (1, 1)
    assert store.sessions.listing_counts(counts) == (2, 1)


def test_foreign_compression_segment_blocks_family_reads_but_a_branch_is_independent(backend, scope_a):
    store = backend.open(scope_a)
    seed_session(store, "root", "desktop", profile_name="owner", end_reason="compression")
    seed_session(store, "tip", "desktop", profile_name="owner", parent_session_id="root")
    seed_session(store, "branch", "desktop", profile_name="other", parent_session_id="root",
                 model_config={"_branched_from": "root"})
    assert store.sessions.family_matches_owner("tip", "owner")
    assert not store.sessions.family_matches_owner("missing", "owner")
    assert not store.sessions.has_unowned_sessions()
    store.holder()._write_sql("UPDATE sessions SET profile_name='other' WHERE id='root'")
    assert not store.sessions.family_matches_owner("tip", "owner")
    store.holder()._write_sql("UPDATE sessions SET profile_name=NULL WHERE id='root'")
    assert store.sessions.family_matches_owner("tip", "owner")
    assert store.sessions.session_ids_match_owner(("tip", "root"), "owner")
    assert not store.sessions.session_ids_match_owner(("tip", "root", "branch"), "owner")
    assert store.sessions.has_unowned_sessions()
