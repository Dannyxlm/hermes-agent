"""Effective picker state, credential revisions and revalidation under profile multiplexing."""
from dataclasses import replace
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from agent.allowance.route import SessionUsageRoute
from hermes_cli import inventory
from tui_gateway import methods_complete, server


@pytest.fixture
def picker(monkeypatch, tmp_path):
    root = tmp_path / "home"
    home = root / "profiles" / "work"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(server, "_profile_home", lambda name: home)
    cache, credentials = {}, {}
    for owner in (methods_complete, server):
        monkeypatch.setattr(owner, "_MODEL_OPTIONS_CACHE", cache)
        monkeypatch.setattr(owner, "_MODEL_OPTIONS_FILE_REVISIONS", credentials)
    monkeypatch.setattr(server, "_sessions", {})
    (home / "config.yaml").write_text(json.dumps({
        "model": {"provider": "first", "default": "m1"},
        "providers": {
            "first": {"base_url": "https://a.invalid", "api_key": "fixture-only-marker"},
            "second": {"base_url": "https://b.invalid"},
        },
        "model_catalog": {"excluded_providers": ["omitted"]},
    }))
    builds = []

    def discover(ctx, **flags):
        builds.append((ctx, flags))
        return {"model": ctx.current_model, "provider": ctx.current_provider,
                "providers": [{"slug": name} for name in ctx.user_providers], "build": len(builds)}

    monkeypatch.setattr(inventory, "build_models_payload", discover)
    monkeypatch.setattr(inventory, "_apply_limits", lambda rows: rows[0].update(limit={"scope": "models"}))
    monkeypatch.setattr(inventory, "_apply_usage", lambda rows, **_: rows[1].update(usage={"windows": [12.5]}))
    monkeypatch.setattr(inventory, "_prewarm_pricing_async", lambda *a, **kw: None)

    def call(sid="draft", model="m1", **flags):
        agent = SimpleNamespace(provider="first", model=model, base_url="https://a.invalid", session_id=sid)
        server._sessions[sid] = {"agent": agent, "profile_home": str(home)}
        return server._methods["model.options"](1, {"profile": "work", "session_id": sid, **flags})["result"]

    return SimpleNamespace(call=call, builds=builds, root=root, home=home, cache=cache)


def test_real_context_fresh_sessions_coalesce_with_full_probe_and_metadata(picker):
    first = picker.call("one")
    first["providers"][1]["usage"]["windows"].clear()
    second = picker.call("two")
    assert second["build"] == 1
    assert second["providers"] == [
        {"slug": "first", "limit": {"scope": "models"}},
        {"slug": "second", "usage": {"windows": [12.5]}},
    ]
    ctx, normal = picker.builds[0]
    assert isinstance(ctx, inventory.ConfigContext)
    assert "fixture-only-marker" in repr(ctx.user_providers) and "fixture-only-marker" not in repr(ctx)
    assert "fixture-only-marker" not in repr(picker.cache)
    assert normal["probe_current_custom_provider"] and not normal["probe_custom_providers"]
    assert normal["non_blocking_catalogs"] and not normal["fast_custom_probe"]
    assert picker.call("three", "m2")["model"] == "m2"
    assert picker.call("four", refresh=True)["build"] == 3
    assert picker.call("five")["build"] == 3
    _, refresh = picker.builds[-1]
    assert refresh["probe_custom_providers"] and not refresh["probe_current_custom_provider"]
    assert not refresh["non_blocking_catalogs"] and refresh["refresh"]


def test_every_effective_field_and_provider_order_participates(picker):
    picker.call()
    ctx, _ = picker.builds[0]
    changes = [
        {"current_provider": "second"}, {"current_model": "m2"}, {"current_base_url": "https://other.invalid"},
        {"user_providers": dict(reversed(ctx.user_providers.items()))},
        {"user_providers": {**ctx.user_providers, "first": {"api_key": "second-marker"}}},
        {"custom_providers": list(reversed(ctx.custom_providers))}, {"excluded_providers": []},
        # Two live chats on one provider, signed in to different accounts.
        {"session_route": SessionUsageRoute("first", "https://a.invalid", "account-one")},
        {"session_route": SessionUsageRoute("first", "https://a.invalid", "account-two")},
    ]
    for n, change in enumerate(changes, start=2):
        variant = replace(ctx, **change)
        assert methods_complete._cached_model_options(picker.home, variant, {})["build"] == n
        assert methods_complete._cached_model_options(picker.home, variant, {})["build"] == n
    assert picker.call()["build"] == 1


def test_inherited_pool_rotation_is_visible_without_refresh(picker, monkeypatch):
    from hermes_cli.auth import read_credential_pool

    def usage(rows, **_):
        rows[1]["usage"] = [item["id"] for item in read_credential_pool("fixture", backup_corrupt=False)]

    monkeypatch.setattr(inventory, "_apply_usage", usage)

    def set_pool(path, name):
        (path / "auth.json").write_text(json.dumps({"credential_pool": {"fixture": [{"id": name}]}}))

    set_pool(picker.root, "first")
    assert picker.call()["providers"][1]["usage"] == ["first"]
    set_pool(picker.root, "other")
    assert picker.call()["providers"][1]["usage"] == ["other"]
    set_pool(picker.home, "local")
    assert picker.call()["providers"][1]["usage"] == ["local"]
    set_pool(picker.root, "third")
    assert picker.call()["providers"][1]["usage"] == ["local"]


@pytest.mark.parametrize("file", [".env", "auth.json"])
def test_identical_replacements_keep_hits_and_changed_content_resets_revisions(picker, file):
    path = picker.home / file
    one, two = ('{"version":1}', '{"version":2}') if file == "auth.json" else ("MARK=A\n", "MARK=B\n")
    path.write_text(one)
    stamp = path.stat().st_mtime_ns
    assert picker.call()["build"] == 1
    for text, build in ((one, 1), (two, 2), (one, 3)):
        temp = path.with_suffix(".next")
        temp.write_text(text)
        os.utime(temp, ns=(stamp, stamp))
        temp.replace(path)
        assert picker.call()["build"] == build
        assert picker.call()["build"] == build


@pytest.mark.parametrize("settled", [True, False])
def test_same_tick_same_length_change_even_if_next_read_is_settled(picker, monkeypatch, settled):
    import utils

    path = picker.home / "auth.json"
    path.write_text('{"version":1}')
    old = utils.file_signature(path.stat())
    actual = utils.file_signature
    monkeypatch.setattr(utils, "file_signature", lambda st: old if st.st_ino == old[2] else actual(st))
    monkeypatch.setattr(utils, "mtime_is_racy", lambda stamp: True)
    assert picker.call()["build"] == 1
    path.write_text('{"version":2}')
    monkeypatch.setattr(utils, "mtime_is_racy", lambda stamp: not settled)
    assert picker.call()["build"] == 2
    assert picker.call()["build"] == 2


def test_unreadable_auth_cannot_reuse_absent_file_or_store_its_result(picker, monkeypatch):
    assert picker.call()["build"] == 1
    path = picker.home / "auth.json"
    original = Path.stat

    def unavailable(self, *args, **kwargs):
        if self == path:
            raise PermissionError
        return original(self, *args, **kwargs)

    ctx, _ = picker.builds[0]
    with monkeypatch.context() as m:
        m.setattr(Path, "stat", unavailable)
        assert methods_complete._cached_model_options(picker.home, ctx, {})["build"] == 2
        assert methods_complete._cached_model_options(picker.home, ctx, {})["build"] == 3
    assert len(picker.cache) == 1
    path.write_text("{}")
    assert picker.call()["build"] == 4


def test_store_change_during_discovery_is_not_published(picker, monkeypatch):
    discover = inventory.build_models_payload

    def rotate(ctx, **flags):
        data = discover(ctx, **flags)
        (picker.home / "auth.json").write_text("{}")
        return data

    with monkeypatch.context() as m:
        m.setattr(inventory, "build_models_payload", rotate)
        assert picker.call()["build"] == 1
    assert not picker.cache
    assert picker.call()["build"] == 2
    assert picker.call()["build"] == 2


def test_settling_config_does_not_expire_picker_or_require_repeated_hashes(picker, monkeypatch):
    from hermes_cli import config_backend

    monkeypatch.setattr("utils.files.mtime_is_racy", lambda stamp: True)
    assert picker.call()["build"] == 1
    ctx, _ = picker.builds[0]
    reader = config_backend.config_change_version
    reads = []

    def count(path):
        reads.append(path)
        return reader(path)

    monkeypatch.setattr(config_backend, "config_change_version", count)
    monkeypatch.setattr("utils.files.mtime_is_racy", lambda stamp: False)
    for _ in range(3):
        assert methods_complete._cached_model_options(picker.home, ctx, {})["build"] == 1
    assert reads == [picker.home / "config.yaml"]
    # Config beyond the six picker fields can still affect pricing and capabilities.
    config = picker.home / "config.yaml"
    data = json.loads(config.read_text())
    config.write_text(json.dumps({**data, "model_overrides": {"m1": {"context_length": 4096}}}))
    assert methods_complete._cached_model_options(picker.home, ctx, {})["build"] == 2


def test_stale_discovery_cannot_overwrite_rotated_credentials(picker, monkeypatch):
    from hermes_constants import get_hermes_home

    assert picker.call(explicit_only=True)["build"] == 1
    (key,) = picker.cache
    timestamp, payload = picker.cache[key]
    picker.cache[key] = (timestamp - 350, payload)
    started, release, done = threading.Event(), threading.Event(), threading.Event()
    scopes = []
    original = inventory.build_models_payload

    class Pending(set):
        def discard(self, value):
            super().discard(value)
            done.set()

    def discover(ctx, **flags):
        data = original(ctx, **flags)
        if data["build"] == 2:
            scopes.append((get_hermes_home(), flags["explicit_only"], flags["refresh"]))
            started.set()
            assert release.wait(5)
        return data

    monkeypatch.setattr(server, "_MODEL_OPTIONS_REVALIDATING", Pending())
    monkeypatch.setattr(inventory, "build_models_payload", discover)
    try:
        assert picker.call(explicit_only=True)["build"] == 1
        assert started.wait(5)
        assert picker.call(explicit_only=True)["build"] == 1
        (picker.home / "auth.json").write_text("{}")
        assert picker.call(explicit_only=True)["build"] == 3
    finally:
        release.set()
    assert done.wait(5)
    assert scopes == [(picker.home, True, False)]
    assert picker.call(explicit_only=True)["build"] == 3
    assert len(picker.builds) == 3
