"""``account_router.manual_only``: a reserved account serves only while it holds the "Use now" pin."""
import json
import time

import pytest

from agent.account_router.router import manual_only_ids, ordered_ids, update_decisions
from agent.account_router.snapshot import merge_meters, pin, read_snapshot, snapshot_path
from agent.account_router.types import AccountMeter, MeterWindow
from agent.credential_pool import CredentialPool, PooledCredential

# "syb" is the best-scoring row and first in static order: without the setting the router picks it.
ROWS = [("syb", "SYB-ANT", "default_claude_max_5x", 5), ("danny", "DANNY-ANT", "default_claude_max_20x", 90),
        ("sj", "SJ-ANT", "default_claude_max_5x", 50)]


def _home(tmp_path, monkeypatch, *, manual=("SYB-ANT",), rows=ROWS, statuses=None):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    config = "credential_pool_strategies:\n  anthropic: smart\n"
    if manual is not None:
        config += "account_router:\n  manual_only:\n    anthropic: " + json.dumps(list(manual)) + "\n"
    (tmp_path / "config.yaml").write_text(config)
    raw = [{"id": id, "label": label, "priority": i, "auth_type": "oauth", "source": "manual",
            "access_token": "fixture-only-" + id, **(statuses or {}).get(id, {})}
           for i, (id, label, _plan, _used) in enumerate(rows)]
    (tmp_path / "auth.json").write_text(json.dumps({"credential_pool": {"anthropic": raw}}))
    return raw


def _meters(now, rows=ROWS):
    return [AccountMeter("anthropic", id, plan, (MeterWindow("weekly", used, now + 86400),), now, "usage_api")
            for id, _label, plan, used in rows]


def _seed_snapshot(tmp_path, now, *, labels=True):
    from agent.account_router.router import load_policy
    merge_meters(snapshot_path("anthropic"), _meters(now), policy=load_policy(), now=now,
                 entry_ids={"anthropic": [r[0] for r in ROWS]},
                 labels={"anthropic": {id: label for id, label, *_ in ROWS}} if labels else None)


def _pool(raw):
    return CredentialPool("anthropic", [PooledCredential.from_dict("anthropic", r) for r in raw])


def _available(raw, model=None):
    return [e.id for e in _pool(raw)._available_entries(model=model)[0]]


def test_unpinned_manual_only_row_is_never_selected(tmp_path, monkeypatch):
    raw = _home(tmp_path, monkeypatch)
    _seed_snapshot(tmp_path, time.time())
    assert "syb" not in _available(raw)
    assert "syb" not in _available(raw, "claude-opus-5-5")
    assert _pool(raw).select().id != "syb"


def test_without_the_setting_the_same_pool_picks_it_first(tmp_path, monkeypatch):
    """Control: the fixture really makes syb the router's top choice."""
    raw = _home(tmp_path, monkeypatch, manual=None)
    _seed_snapshot(tmp_path, time.time())
    assert _available(raw)[0] == "syb"


def test_pinned_manual_only_row_is_first_until_the_pin_expires(tmp_path, monkeypatch):
    raw = _home(tmp_path, monkeypatch)
    now = time.time()
    _seed_snapshot(tmp_path, now)
    pin("anthropic", "syb", now=now)
    assert _available(raw)[0] == "syb"
    assert _pool(raw).select().id == "syb"
    pin("anthropic", "syb", now=now - 7 * 3600)  # a 6 h pin set 7 h ago
    assert "syb" not in _available(raw)


def test_only_manual_only_rows_left_means_no_entries(tmp_path, monkeypatch):
    """Not even a last resort: the pool is empty, so the normal provider fallback applies."""
    dead = {"last_status": "dead", "last_status_at": time.time()}
    raw = _home(tmp_path, monkeypatch, statuses={"danny": dead, "sj": dead})
    _seed_snapshot(tmp_path, time.time())
    pool = _pool(raw)
    assert pool._available_entries()[0] == []
    assert pool.select() is None
    assert pool.has_available() is False


def test_unreadable_snapshot_still_excludes_manual_only_rows(tmp_path, monkeypatch):
    raw = _home(tmp_path, monkeypatch)
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "account_router.json").write_text("{not json")
    assert _available(raw) == ["danny", "sj"]


def test_written_decisions_never_top_a_manual_only_row_but_meters_still_read(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    now = time.time()
    _seed_snapshot(tmp_path, now)
    state = read_snapshot(snapshot_path("anthropic"), cached=False)
    assert set(state["entries"]["anthropic"]) == {"syb", "danny", "sj"}  # CloudGauge projection unchanged
    assert set(state["meters"]["anthropic"]) == {"syb", "danny", "sj"}
    for scope, decision in state["decisions"]["anthropic"].items():
        assert "syb" not in decision["order"], scope
    # A later header capture with no labels still honours the saved label.
    merge_meters(snapshot_path("anthropic"), _meters(now + 120)[:1], policy=json.loads(json.dumps(
        {"manual_only": {"anthropic": ["SYB-ANT"]}})), now=now + 120, partial=True)
    state = read_snapshot(snapshot_path("anthropic"), cached=False)
    assert all("syb" not in d["order"] for d in state["decisions"]["anthropic"].values())


def test_router_status_shows_manual_only_rows_last_with_their_meter(tmp_path, monkeypatch):
    from hermes_cli import auth_router
    _home(tmp_path, monkeypatch)
    now = time.time()
    _seed_snapshot(tmp_path, now)
    for row in auth_router.status(["anthropic"]):
        order = row["order"]
        assert order[0]["entry_id"] != "syb"
        assert order[-1] == {**order[-1], "entry_id": "syb", "manual_only": True, "pinned": False}
        assert order[-1]["score"] is not None and order[-1]["meter_age_seconds"] is not None
        assert not any(r["manual_only"] for r in order[:-1])
    pin("anthropic", "syb", now=now)
    rows = auth_router.status(["anthropic"])
    assert all(r["order"][0]["entry_id"] == "syb" and r["order"][0]["pinned"] for r in rows)
    assert [r["entry_id"] for r in rows[0]["order"]].count("syb") == 1


@pytest.mark.parametrize("names, expected", [
    (["SYB-ANT"], {"syb"}), (["syb-ant "], {"syb"}), ("SYB-ANT", {"syb"}),  # label, any case, bare string
    (["sj"], {"sj"}),  # exact row id
    (["SYB-ANT", "DANNY-ANT"], {"syb", "danny"}),
    ([], set()), (None, set()), ([3, None, ""], set()), ({"x": 1}, set()),
])
def test_manual_only_matching(names, expected):
    labels = {id: label for id, label, *_ in ROWS}
    assert manual_only_ids("anthropic", {"manual_only": {"anthropic": names}}, labels) == expected
    assert manual_only_ids("openai-codex", {"manual_only": {"anthropic": names}}, labels) == set()


def test_a_relogin_under_the_same_label_stays_manual_only(tmp_path, monkeypatch):
    rows = [("syb-new", "SYB-ANT", "default_claude_max_5x", 5), *ROWS[1:]]
    raw = _home(tmp_path, monkeypatch, rows=rows)
    assert "syb-new" not in _available(raw)


def test_ordered_ids_pin_on_a_manual_row_only_for_rows_in_the_pool():
    now = time.time()
    meters = {m.entry_id: m for m in _meters(now)}
    state = {"pins": {"anthropic": {"entry_id": "gone", "until": now + 60}}}
    order = ordered_ids("anthropic", None, ["danny", "sj"], meters, state, now, {}, manual=frozenset({"syb"}))
    assert sorted(order) == ["danny", "sj"]


def test_update_decisions_moves_off_a_previously_chosen_manual_row_immediately():
    now = time.time()
    meters = {m.entry_id: m for m in _meters(now)}
    state = {"labels": {"anthropic": {"syb": "SYB-ANT"}},
             "decisions": {"anthropic": {"all": {"order": ["syb", "danny", "sj"], "decided_at": now}}}}
    update_decisions(state, "anthropic", ["syb", "danny", "sj"], meters, now + 1,
                     {"manual_only": {"anthropic": ["SYB-ANT"]}})
    assert state["decisions"]["anthropic"]["all"]["order"][0] != "syb"
    assert "syb" not in state["decisions"]["anthropic"]["all"]["order"]


def test_a_profile_borrowing_the_root_pool_honours_the_root_reservation(tmp_path, monkeypatch):
    """Team profiles have no rows or router config of their own; the root owner's setting binds them."""
    import hermes_constants
    raw = _home(tmp_path, monkeypatch)
    _seed_snapshot(tmp_path, time.time())
    profile = tmp_path / "profiles" / "atlas"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text("credential_pool_strategies:\n  anthropic: smart\n")
    monkeypatch.setattr(hermes_constants, "_get_platform_default_hermes_home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(profile))
    from agent.account_router.router import load_policy
    assert load_policy()["manual_only"] == {"anthropic": ["SYB-ANT"]}
    assert snapshot_path("anthropic") == tmp_path / "state" / "account_router.json"
    assert "syb" not in _available(raw)
    pin("anthropic", "syb", now=time.time())  # Use now on the root still wins in the profile
    assert _available(raw)[0] == "syb"


@pytest.mark.parametrize("router_cfg", ["junk", "[1, 2]", "null"])
def test_a_malformed_profile_router_config_keeps_the_root_reservation(tmp_path, monkeypatch, router_cfg):
    import hermes_constants
    raw = _home(tmp_path, monkeypatch)
    profile = tmp_path / "profiles" / "vox"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text(
        "credential_pool_strategies:\n  anthropic: smart\naccount_router: " + router_cfg + "\n")
    monkeypatch.setattr(hermes_constants, "_get_platform_default_hermes_home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(profile))
    from agent.account_router.router import load_policy
    assert load_policy()["manual_only"] == {"anthropic": ["SYB-ANT"]}
    assert "syb" not in _available(raw)
