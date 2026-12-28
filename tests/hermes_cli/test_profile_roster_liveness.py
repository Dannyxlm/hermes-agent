"""The public profile roster shares work only during its own read."""
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

import hermes_constants
from gateway import host_attach, host_rendezvous, host_topology, status
from hermes_cli import gateway_multiplex_served, profiles
from hermes_cli.web_routers.profile_sessions_cache import invalidate_profiles_list_cache
from hermes_cli.web_routers.profiles import _profile_to_dict, list_profiles_endpoint


@pytest.fixture
def roster(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(hermes_constants, "_default_hermes_root_memo", None)
    homes = {"default": root, **{name: root / "profiles" / name for name in ("a", "b", "c", "d")}}
    for name, home in homes.items():
        home.mkdir(parents=True)
        (home / "config.yaml").write_text(f"model: {{default: demo/{name}}}\n", encoding="utf-8")
        profiles.write_profile_meta(home, display_name=f"Display {name}", description=f"Group {name}")

    calls = Counter()
    shared = SimpleNamespace(pid=9, home=str(root), create_time=1, profiles=tuple(homes))
    owner = SimpleNamespace(shared=shared, own={root: 9}, runtime={}, live=True, failing=set())

    def read_record(*args):
        calls["record"] += 1
        return owner.shared

    def identify(home):
        calls["identify"] += 1
        record = owner.shared
        return {"pid": record.pid, "hermes_home": str(home), "served_profiles": list(record.profiles)}

    def pid(path, *, cleanup_stale):
        calls["pid", path.parent] += 1
        if cleanup_stale:
            calls["cleanup"] += 1
        return owner.own.get(path.parent)

    def runtime(path):
        calls["runtime", path.parent] += 1
        if path.parent in owner.failing:
            raise OSError("fixture read failed")
        return owner.runtime.get(path.parent)

    probe = host_topology.host_gateway_topology

    def topology():
        calls["topology"] += 1
        return probe()

    monkeypatch.setattr(host_rendezvous, "read_record", read_record)
    monkeypatch.setattr(host_rendezvous, "record_names_live_owner", lambda record: owner.live)
    monkeypatch.setattr(host_topology, "host_gateway_topology", topology)
    monkeypatch.setattr(host_attach, "_cached_probe", None)
    monkeypatch.setattr(host_attach, "_identify", identify)
    monkeypatch.setattr(status, "get_running_pid", pid)
    monkeypatch.setattr(status, "read_runtime_status", runtime)
    monkeypatch.setattr(status, "get_runtime_status_running_pid", lambda *a, **kw: None)
    monkeypatch.setattr(gateway_multiplex_served, "live_default_gateway_pid", lambda: None)
    from hermes_cli import web_server_gateway
    web_server_gateway.invalidate_roster_host_cache()
    return homes, owner, calls


async def _rows():
    # Each call stands for a poll after the list's few-second reuse window.
    invalidate_profiles_list_cache()
    result = await list_profiles_endpoint()
    return {row["name"]: row for row in result["profiles"]}


@pytest.mark.asyncio
async def test_poll_observes_one_host_and_each_home_once(roster):
    homes, owner, calls = roster
    owner.own[homes["c"]] = 11  # separate process claims even a host-listed profile
    owner.failing.add(homes["b"])  # a missing local status still falls through to the host
    expected = {
        name: _profile_to_dict(profiles._profile_info(name, home, is_default=name == "default"))
        for name, home in homes.items()
    }
    host_attach.invalidate_host_gateway_cache()
    calls.clear()
    rows = await _rows()
    assert rows == expected
    assert {name for name, row in rows.items() if row["gateway_shared"]} == {"a", "b", "d"}
    assert calls["cleanup"] == 0
    assert all(calls["pid", home] == 1 for home in homes.values())
    assert all(calls["runtime", home] <= 1 for home in homes.values())
    assert calls["topology"] == calls["identify"] == 1


@pytest.mark.asyncio
async def test_new_poll_cannot_inherit_membership_when_gateway_disappears_or_changes(roster, monkeypatch):
    from hermes_cli import web_server_gateway
    monkeypatch.setattr(web_server_gateway, "_ROSTER_HOST_TTL_S", 0.0)
    homes, owner, _ = roster
    assert (await _rows())["a"]["gateway_shared"]
    owner.live = False
    owner.own.clear()
    assert not any(row["gateway_running"] for row in (await _rows()).values())
    owner.live = True
    owner.shared = SimpleNamespace(pid=15, home=str(homes["b"]), create_time=2, profiles=("b", "c"))
    owner.own[homes["b"]] = 15
    rows = await _rows()
    assert {name for name, row in rows.items() if row["gateway_running"]} == {"b", "c"}
    assert not rows["b"]["gateway_shared"] and rows["c"]["gateway_shared"]
    owner.shared.home = str(homes["default"].parent / "other-tenant")
    owner.own.clear()
    assert not any(row["gateway_running"] for row in (await _rows()).values())


@pytest.mark.asyncio
async def test_same_path_replacement_and_legacy_membership_are_reread_on_each_poll(roster, monkeypatch):
    from hermes_cli import web_server_gateway
    monkeypatch.setattr(web_server_gateway, "_ROSTER_HOST_TTL_S", 0.0)
    homes, owner, _ = roster
    root, home = homes["default"], homes["a"]
    owner.shared = None
    owner.runtime[root] = {"served_profiles": ["a"]}
    monkeypatch.setattr(gateway_multiplex_served, "live_default_gateway_pid", lambda: owner.own.get(root))
    (root / "config.yaml").write_text("gateway: {multiplex_profiles: true}\n", encoding="utf-8")
    assert (await _rows())["a"]["gateway_shared"]
    owner.runtime[root] = {"served_profiles": []}
    assert not (await _rows())["a"]["gateway_running"]  # empty roster beats configuration
    owner.runtime[root] = {}
    assert (await _rows())["a"]["gateway_shared"]  # no roster uses the explicit setting
    owner.runtime[root] = {"served_profiles": ["b"]}
    home.rename(root / "previous")
    assert "a" not in await _rows()
    home.mkdir()
    (home / "config.yaml").write_text("gateway: {standalone: true}\n", encoding="utf-8")
    owner.own[home] = 22
    rows = await _rows()
    assert rows["a"]["gateway_running"] and not rows["a"]["gateway_shared"]
    assert rows["a"]["description"] == ""
    owner.own.pop(home)
    profiles.parked_marker_path(home).touch()
    assert not (await _rows())["a"]["gateway_running"]


@pytest.mark.asyncio
async def test_read_does_not_seed_lifecycle_cache_or_skip_profile_pid_checks(roster, monkeypatch):
    from hermes_cli import web_server_gateway
    from hermes_cli.web_server_gateway import _has_own_gateway
    monkeypatch.setattr(web_server_gateway, "_ROSTER_HOST_TTL_S", 0.0)

    homes, owner, calls = roster
    profile = homes["a"]
    profiles.list_profiles(lazy_skill_count=True, include_liveness=False)
    assert not calls
    assert (await _rows())["a"]["gateway_shared"]
    owner.own[profile] = 11
    assert _has_own_gateway(profile)
    owner.own.pop(profile)
    assert not _has_own_gateway(profile)
    owner.live = False
    assert not (await _rows())["a"]["gateway_running"]


@pytest.mark.asyncio
async def test_a_failed_host_status_body_cannot_hide_a_separate_owner(roster):
    homes, owner, calls = roster
    owner.own[homes["c"]] = 11
    owner.failing.add(homes["default"])
    rows = await _rows()
    assert rows["c"]["gateway_running"] and not rows["c"]["gateway_shared"]
    assert rows["a"]["gateway_shared"]
    assert not calls["runtime", homes["default"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_changed", [True, False])
async def test_switch_during_poll_never_splices_two_served_sets(roster, monkeypatch, owner_changed):
    homes, owner, _ = roster
    owner.own.clear()
    owner.shared.profiles = ("default", "a")
    original = host_rendezvous.read_record
    probes = []

    def switch(*args):
        if len(probes) == 1:
            if owner_changed:
                owner.shared = SimpleNamespace(pid=15, home=str(homes["b"]), create_time=3, profiles=("b", "c"))
            else:
                owner.shared.profiles = ("b", "c")  # a rescan by the same owner
        probes.append(owner.shared.pid)
        return original(*args)

    monkeypatch.setattr(host_rendezvous, "read_record", switch)
    rows = await _rows()
    assert {name for name, row in rows.items() if row["gateway_running"]} == {"b", "c"}
    assert rows["c"]["gateway_shared"] and rows["b"]["gateway_shared"] is not owner_changed
