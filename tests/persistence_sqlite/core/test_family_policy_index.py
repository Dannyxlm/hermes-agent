"""Family's physical-target lookup must not parse every frozen launch policy."""
import json
import sqlite3

import pytest

from hermes_family import read_profile
from persistence.sqlite._schema_ddl import LOCAL_RECEIPT_TARGET_INDEX_SQL
from tests.persistence_sqlite.core._fork_store import SessionDB


def test_policy_target_lookup_is_bounded_and_preserves_alias_owners(tmp_path):
    path = tmp_path / "state.db"
    with SessionDB(path) as db:
        db.create_session("tip", source="local")
        for logical, target, owner in (("logical-a", "tip", "alice"),
                                        ("logical-z", "tip", "zoe"),
                                        ("foreign", "other", "bob")):
            db.set_meta("gateway.local_policy.v1:" + logical, json.dumps({
                "entry": {"session_id": target}, "principal_id": owner, "policy": "x" * 10000}))
        db.set_meta("gateway.local_policy.v1:invalid", "not json")
        db.set_meta("unrelated", "not json")
    statements = []
    snapshot = read_profile("default", path, seeds=[("default", "tip")],
                            walk="lineage", trace=statements.append)
    assert snapshot.aliases == {"logical-a": "tip", "logical-z": "tip"}
    assert snapshot.owners == {"logical-a": "alice", "logical-z": "zoe", "tip": "zoe"}
    with sqlite3.connect(path) as conn:
        plans = [row[3] for sql in statements if "FROM state_meta" in sql
                 for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]
    assert any("idx_state_meta_local_target" in plan and "<expr>=" in plan for plan in plans), plans


def test_policy_target_index_reconciles_and_tracks_in_place_rotation(tmp_path):
    path = tmp_path / "state.db"
    with SessionDB(path) as db:
        db.create_session("old", source="local")
        db.create_session("new", source="local")
        db.set_meta("gateway.local_policy.v1:logical", json.dumps({
            "entry": {"session_id": "old"}, "principal_id": "owner"}))
        db._conn.execute("DROP INDEX IF EXISTS idx_state_meta_local_target")
    with SessionDB(path) as db:
        indexes = {r[1] for r in db._conn.execute("PRAGMA index_list(state_meta)")}
        assert "idx_state_meta_local_target" in indexes
        db.set_meta("gateway.local_policy.v1:logical", json.dumps({
            "entry": {"session_id": "new"}, "principal_id": "owner"}))
    assert read_profile("default", path, seeds=[("default", "old")], walk="lineage").aliases == {}
    assert read_profile("default", path, seeds=[("default", "new")], walk="lineage").aliases == {"logical": "new"}


def test_policy_target_lookup_uses_target_index_after_analyze_and_sorts_in_python(tmp_path):
    """After ANALYZE with hundreds of local_policy blobs, omitting SQL ORDER BY key keeps
    SQLite on idx_state_meta_local_target instead of range-scanning idx_state_meta_local_policy_target."""
    path = tmp_path / "state.db"
    pad = "x" * 4096
    with SessionDB(path) as db:
        db.create_session("tip", source="local")
        for i in range(250):
            db.set_meta(f"gateway.local_policy.v1:noise-{i:04d}", json.dumps({
                "entry": {"session_id": f"other-{i:04d}"}, "principal_id": f"p-{i}", "policy": pad}))
        # Insert logical-z BEFORE logical-a so physical/index order differs from key sort order.
        db.set_meta("gateway.local_policy.v1:logical-z", json.dumps({
            "entry": {"session_id": "tip"}, "principal_id": "zoe", "policy": pad}))
        db.set_meta("gateway.local_policy.v1:logical-a", json.dumps({
            "entry": {"session_id": "tip"}, "principal_id": "alice", "policy": pad}))
        db._conn.execute("ANALYZE")
        db._conn.commit()
    statements = []
    snapshot = read_profile("default", path, seeds=[("default", "tip")],
                            walk="lineage", trace=statements.append)
    assert snapshot.aliases == {"logical-a": "tip", "logical-z": "tip"}
    assert snapshot.owners == {"logical-a": "alice", "logical-z": "zoe", "tip": "zoe"}
    with sqlite3.connect(path) as conn:
        plans = [row[3] for sql in statements if "FROM state_meta" in sql
                 for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]
    assert any("idx_state_meta_local_target" in plan and "<expr>=" in plan for plan in plans), plans
    assert not any("idx_state_meta_local_policy_target" in plan for plan in plans), plans


@pytest.mark.parametrize("analyzed", [False, True], ids=["fresh", "analyzed"])
@pytest.mark.parametrize("index", ["family", "handoff", "missing"])
def test_policy_targets_resolve_the_same_on_every_index_definition(tmp_path, index, analyzed):
    """Two releases used one index name for different expressions, and a store may have neither yet."""
    path = tmp_path / "state.db"
    prefix = "gateway.local_policy.v1:"
    with SessionDB(path) as db:
        for sid in ("tip", "7", "07"):
            db.create_session(sid, source="local")
        for logical, target, owner in (
                ("logical-z", "tip", "zoe"), ("logical-a", "tip", "alice"), ("logical-\u00e9", "tip", "eve"),
                ("text", "7", "text-owner"), ("number", 7, "number-owner"), ("padded", "07", "padded-owner"),
                *((f"noise-{i:04d}", f"other-{i:04d}", "p") for i in range(400))):
            db.set_meta(prefix + logical, json.dumps({
                "entry": {"session_id": target}, "principal_id": owner, "policy": "x" * 1024}))
        db.set_meta(prefix + "invalid", "not json")
        if index != "family":
            db._conn.execute("DROP INDEX idx_state_meta_local_target")
        if index == "handoff":
            db._conn.execute(LOCAL_RECEIPT_TARGET_INDEX_SQL)
        if analyzed:
            db._conn.execute("ANALYZE")
        db._conn.commit()

    statements: list[str] = []
    tip = read_profile("default", path, seeds=[("default", "tip")], walk="lineage", trace=statements.append)
    seven = read_profile("default", path, seeds=[("default", "7")], walk="lineage")

    assert tip.aliases == {"logical-a": "tip", "logical-z": "tip", "logical-\u00e9": "tip"}
    assert tip.owners == {"logical-a": "alice", "logical-z": "zoe", "logical-\u00e9": "eve", "tip": "eve"}
    # JSON comparison: the number 7 is not the session id "7", and neither is "07".
    assert seven.aliases == {"text": "7"}
    with sqlite3.connect(path) as conn:
        plans = [row[3] for sql in statements if "FROM state_meta" in sql
                 for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]
    searched = [plan for plan in plans if "idx_state_meta_local_target" in plan and "<expr>=" in plan]
    assert plans and bool(searched) == (index != "missing"), plans
