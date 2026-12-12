"""Cross-profile Files discovery and cache keys use each profile's config backend."""
from types import SimpleNamespace

from hermes_cli import config_backend
from tests.tui_gateway import test_files_all_profiles as profiles
from tui_gateway import methods_files

mobile_home = profiles.mobile_home
peer = profiles.peer
multi_profile_indexed = profiles.multi_profile_indexed


def test_profile_discovery_keeps_database_and_regular_config_markers(tmp_path):
    siblings = tmp_path / "profiles"
    for name in ("database", "configured", "directory", "empty"):
        (siblings / name).mkdir(parents=True)
    (siblings / "database" / "state.db").touch()
    (siblings / "configured" / "config.yaml").touch()
    (siblings / "directory" / "config.yaml").mkdir()
    server = SimpleNamespace(_hermes_home=tmp_path)
    assert methods_files._all_profile_names(server, "default") == ["default", "configured", "database"]


def test_backend_discovers_live_profile_without_local_config(tmp_path, monkeypatch):
    siblings = tmp_path / "profiles"
    (siblings / "empty").mkdir(parents=True)
    (siblings / "active").mkdir()
    (siblings / "active" / "profile.yaml").touch()
    backend = SimpleNamespace(exists=lambda home: True)
    monkeypatch.setattr(config_backend, "get_config_backend", lambda: backend)
    server = SimpleNamespace(_hermes_home=tmp_path)
    assert methods_files._all_profile_names(server, "default") == ["default", "active"]


def test_files_cache_tracks_profile_backend_revision(tmp_path, monkeypatch):
    home = tmp_path / "profiles" / "active"
    home.mkdir(parents=True)
    (home / "state.db").touch()
    versions = {home: ("first",)}
    backend = SimpleNamespace(version=versions.__getitem__)
    monkeypatch.setattr(config_backend, "get_config_backend", lambda: backend)
    server = SimpleNamespace(_profile_home=lambda name: tmp_path / "profiles" / name)
    before = methods_files._all_profiles_fingerprint(server, ["active"])
    versions[home] = ("second",)
    assert methods_files._all_profiles_fingerprint(server, ["active"]) != before


def test_warm_files_query_rechecks_sibling_config(multi_profile_indexed, monkeypatch):
    home, _ = multi_profile_indexed
    # A single time-bounded refresh can leave a cold page on a busy host.
    # Finish the fixture scans before comparing two warm reads.
    for name in ("default", "ops", "matisse", "iris"):
        root = home if name == "default" else home / "profiles" / name
        with profiles.server._session_profile_runtime_scope({"profile_home": str(root)}, hydrate_secrets=False):
            index = profiles.deliverable_store(name, files_index=True)
            for _ in range(8):
                if not index.snapshot()["refresh_pending"]:
                    break
                index.refresh(max_sessions=50)
            assert not index.snapshot()["refresh_pending"], name

    calls = []
    query = methods_files.query_index

    def record(index, principal, params, *, links):
        calls.append(params["profile"])
        return query(index, principal, params, links=links)

    monkeypatch.setattr(methods_files, "query_index", record)

    def listing():
        return profiles.rpc("files.index", profile="default", all_profiles=True, limit=10)["result"]

    first = listing()
    assert first["coverage"]["complete"] and not first["coverage"]["refresh_pending"]
    assert first["totals"]["media"] == 2 and first["totals"]["files"] == 1
    assert "matisse" in calls
    calls.clear()
    assert listing() == first
    assert calls == []
    path = home / "profiles" / "matisse" / "config.yaml"
    config_backend.write_config_key(path, "display.skin", "default")
    assert listing()["totals"] == first["totals"]
    assert "matisse" in calls
