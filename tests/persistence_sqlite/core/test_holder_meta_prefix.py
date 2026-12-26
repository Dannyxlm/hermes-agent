"""Scheduler polls must not visit the unrelated policy and recovery payloads in state_meta."""
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder


def test_empty_prefix(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        store.state_meta.set("loop:s1", "1")
        assert raw_holder(store).list_meta_prefix("") == []


def test_prefix_poll_filters_on_the_key_index_before_loading_values(tmp_path, monkeypatch):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        holder = raw_holder(store)
        keys = ["LOOP:%_\\z", "loop:XX\\a", "loop:%_\\a", "loop:%_xa"]
        for index, key in enumerate(keys):
            store.state_meta.set(key, str(index))
        store.state_meta.set("policy:unrelated", "x" * 30000)
        statements = []
        read = holder._read_all

        def trace(sql, params):
            statements.append((sql, params))
            return read(sql, params)

        monkeypatch.setattr(holder, "_read_all", trace)
        assert holder.list_meta_prefix("loop:%_\\") == [(keys[0], "0"), (keys[2], "2")]
        assert holder.list_meta_prefix("heartbeat:") == []
        assert len(statements) == 2
        for sql, params in statements:
            details = [row[3] for row in read("EXPLAIN QUERY PLAN " + sql, params)]
            assert any(("COVERING INDEX" in plan or "USING INDEX sqlite_autoindex_state_meta_1" in plan) for plan in details), details
            assert "SCAN state_meta" not in details
            assert not any("TEMP B-TREE FOR ORDER BY" in plan for plan in details), details
