"""Session page totals follow listing visibility, including archived recovery."""

from starlette.testclient import TestClient


def test_hidden_sessions_only_count_in_archived_recovery(_isolate_hermes_home):
    from hermes_cli.web_server import app, _SESSION_HEADER_NAME, _SESSION_TOKEN
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session

    client = TestClient(app)
    client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    with open_persistence(profile_scope()) as store:
        for sid in ("visible", "hidden", "recoverable"):
            seed_session(store, sid, "cli")
        store.sessions.set_hidden("hidden", True)
        store.sessions.set_hidden("recoverable", True)
        store.sessions.set_archived("recoverable", True)

    for route in ("/api/profiles/sessions", "/api/sessions"):
        for mode, expected in (("exclude", "visible"), ("include", "visible"), ("only", "recoverable")):
            page = client.get(route, params={"profile": "default", "archived": mode, "min_messages": 0}).json()
            assert [row["id"] for row in page["sessions"]] == [expected]
            assert page["total"] == 1


def test_archived_profiles_pages_do_not_lose_rows_to_non_archived_pins(_isolate_hermes_home):
    from hermes_cli.web_server import app, _SESSION_HEADER_NAME, _SESSION_TOKEN
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session

    client = TestClient(app)
    client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN

    with open_persistence(profile_scope()) as store:
        for sid in ("archive-a", "archive-b"):
            seed_session(store, sid, "cli")
            seed_messages(store, sid, {"role": "user", "content": "hi"})
            store.sessions.set_archived(sid, True)
        seed_session(store, "live-pin", "cli")
        seed_messages(store, "live-pin", {"role": "user", "content": "hi"})
        store.sessions.set_pinned("live-pin", True)

    for route in ("/api/profiles/sessions?profile=default", "/api/sessions?profile=default"):
        pages = [client.get(f"{route}&limit=1&offset={offset}&archived=only") for offset in (0, 1)]
        assert all(response.status_code == 200 for response in pages)
        assert [response.json()["total"] for response in pages] == [2, 2]
        assert {row["id"] for response in pages for row in response.json()["sessions"] if row["archived"]} == {"archive-a", "archive-b"}
        # Desktop keeps the first limit rows plus pins. Backfill must follow
        # the archived window or that trim discards an archived row forever.
        assert all(response.json()["sessions"][0]["archived"] for response in pages)
        assert all(any(row["id"] == "live-pin" for row in response.json()["sessions"]) for response in pages)


def test_archived_pin_does_not_consume_a_live_position(_isolate_hermes_home):
    from hermes_cli.web_server import app, _SESSION_HEADER_NAME, _SESSION_TOKEN
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session

    client = TestClient(app)
    client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    with open_persistence(profile_scope()) as store:
        for sid in ("old", "recent", "archive-pin"):
            seed_session(store, sid, "desktop")
            seed_messages(store, sid, {"role": "user", "content": sid})
        store.sessions.set_pinned("archive-pin", True)
        store.sessions.set_archived("archive-pin", True)

    for route in ("/api/profiles/sessions?profile=default", "/api/sessions?profile=default"):
        for offset, expected in enumerate(("recent", "old")):
            page = client.get(f"{route}&limit=1&offset={offset}&archived=exclude&order=created").json()
            assert page["total"] == 2
            assert [row["id"] for row in page["sessions"]] == [expected, "archive-pin"]
        page = client.get(f"{route}&limit=1&archived=include&order=created").json()
        assert page["total"] == 3
        assert [row["id"] for row in page["sessions"]] == ["archive-pin"]

    sidebar = client.get("/api/profiles/sessions/sidebar?recents_profile=default&recents_limit=1").json()
    assert [row["id"] for row in sidebar["recents"]["sessions"]] == ["recent", "archive-pin"]
    assert sidebar["recents"]["profiles_truncated"] == {"default": True}
    full = client.get("/api/profiles/sessions/sidebar?recents_profile=default&recents_limit=2").json()
    assert full["recents"]["profiles_truncated"] == {"default": False}


def test_totals_match_hidden_visibility_except_archived_recovery(_isolate_hermes_home):
    from hermes_cli.web_server import app, _SESSION_HEADER_NAME, _SESSION_TOKEN
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session

    client = TestClient(app)
    client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    with open_persistence(profile_scope()) as store:
        for sid in ("live", "hidden-live", "archived", "hidden-archived", "thread"):
            seed_session(store, sid, "desktop", hidden=sid.startswith("hidden"), archived=sid.endswith("archived"))
            seed_messages(store, sid, {"role": "user", "content": sid})
        store.sessions.record_launch("thread:child", kind="lane", launcher_profile="default",
                                     launcher_session_id="live", child_profile="default")
        store.sessions.bind_launch("thread:child", child_session_id="thread")

    recents = client.get("/api/profiles/sessions/sidebar?recents_profile=default&recents_limit=1").json()["recents"]
    assert [row["id"] for row in recents["sessions"]] == ["live"]
    assert recents["profiles_usage"]["default"]["sessions"] == 1
    assert recents["profiles_truncated"] == {"default": False}

    for route in ("/api/profiles/sessions?profile=default", "/api/sessions?profile=default"):
        for mode, expected in (("exclude", {"live"}), ("include", {"live", "archived"}),
                               ("only", {"archived", "hidden-archived"})):
            page = client.get(f"{route}&archived={mode}").json()
            assert {row["id"] for row in page["sessions"]} == expected
            assert page["total"] == len(expected)
            if "archived_count" in page:
                assert page["archived_count"] == 2
