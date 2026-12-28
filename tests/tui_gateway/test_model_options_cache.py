"""``model.options`` is built once per profile, config and credential state, not on every chat open.

Building the picker is about a second of credential-pool and provider probes; the phone asks for it on
every chat open. Counted by builder invocations behind the real RPC handler.
"""
from types import SimpleNamespace

import pytest

from hermes_cli.inventory import ConfigContext
from tui_gateway import server


@pytest.fixture
def options(monkeypatch, tmp_path):
    homes = {name: tmp_path / "profiles" / name for name in ("work", "play")}
    for home in homes.values():
        home.mkdir(parents=True)
    context = SimpleNamespace(current_provider="anthropic", current_model="sonnet")
    builds = []
    monkeypatch.setattr(server, "_profile_home", lambda name: homes.get(name))
    monkeypatch.setattr(server, "_model_picker_context", lambda agent: ConfigContext(context.current_provider, context.current_model, "", {}, []))
    cache = {}
    monkeypatch.setattr(server, "_MODEL_OPTIONS_CACHE", cache, raising=False)

    def build(ctx, **kwargs):
        builds.append(kwargs)
        return {"providers": [{"slug": f"build-{len(builds)}"}]}

    monkeypatch.setattr("hermes_cli.inventory.build_model_options_payload", build)

    def call(profile="work", **params):
        response = server._methods["model.options"](1, {"profile": profile, **params})
        return response["result"]["providers"][0]["slug"]

    call.__dict__.update(builds=builds, homes=homes, context=context, cache=cache)
    return call


def test_repeated_opens_build_once_and_each_gets_its_own_copy(options):
    assert [options() for _ in range(3)] == ["build-1"] * 3
    assert len(options.builds) == 1
    first = server._methods["model.options"](1, {"profile": "work"})["result"]
    first["providers"].clear()
    assert server._methods["model.options"](1, {"profile": "work"})["result"]["providers"] == [{"slug": "build-1"}]


def test_each_profile_and_each_flag_set_has_its_own_picker(options):
    assert (options("work"), options("play"), options("work", include_unconfigured=True)) == (
        "build-1", "build-2", "build-3")
    assert options("work") == "build-1" and options("play") == "build-2"


def test_refresh_rebuilds_and_what_it_built_is_served_next(options):
    assert options() == "build-1"
    assert options(refresh=True) == "build-2"
    assert options() == "build-2"


@pytest.mark.parametrize("name", [".env", "auth.json"])
def test_a_credential_change_rebuilds(options, name):
    assert options() == "build-1"
    (options.homes["work"] / name).write_text("KEY=1\n")
    assert options() == "build-2"
    assert options() == "build-2"


def test_a_session_that_switched_model_gets_its_own_picker(options):
    assert options() == "build-1"
    options.context.current_model = "opus"
    assert options() == "build-2"


@pytest.mark.parametrize("size", [16, 32, 64])
def test_refresh_at_capacity_preserves_unrelated_pickers(options, size):
    def ask(index, **kwargs):
        options.context.current_model = f"owner-{index // 2}"
        return options(explicit_only=bool(index % 2), **kwargs)

    initial = [ask(i) for i in range(size)]
    middle = size // 2
    replacement = ask(middle, refresh=True)
    assert replacement != initial[middle]
    initial[middle] = replacement
    assert [ask(i) for i in range(size)] == initial
    assert len(options.builds) == size + 1


def test_a_new_model_keeps_recent_pickers_bounded_and_independent(options):
    # Keep one frequently used picker hot while colder ones turn over.
    for i in range(80):
        options.context.current_model = "active"
        assert options() == "build-1"
        options.context.current_model = f"alternate-{i}"
        assert options() == f"build-{i + 2}"
    assert len(options.cache) == 64
    options.context.current_model = "alternate-0"
    assert options() == "build-82"


def test_byte_budget_preserves_full_responses_and_hot_pickers(options, monkeypatch):
    import json

    size = len(json.dumps({"providers": [{"slug": "build-1"}]}))
    monkeypatch.setattr(server, "_MODEL_OPTIONS_MAX_BYTES", 2 * size)
    assert options() == "build-1"
    assert options("play") == "build-2"
    assert options() == "build-1"  # promote
    assert options(explicit_only=True) == "build-3"
    assert options() == "build-1"
    assert options("play") == "build-4"
    assert sum(len(v) for _, v in options.cache.values()) == 2 * size

    # A refresh too large to cache must not expose the older, smaller picker next time.
    huge = {"providers": [{"slug": "X" * (3 * size)}]}
    with monkeypatch.context() as m:
        m.setattr("hermes_cli.inventory.build_model_options_payload", lambda *a, **kw: huge)
        assert options(refresh=True) == "X" * (3 * size)
    assert options("play") == "build-4"
    assert options() == "build-5"


def test_an_old_picker_expires(options, monkeypatch):
    assert options() == "build-1"
    monkeypatch.setattr(server, "_MODEL_OPTIONS_TTL_S", 0.0)
    assert options() == "build-2"
