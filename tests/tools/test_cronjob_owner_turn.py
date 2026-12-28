"""``cron.owner_skips_cards``: on a turn the owner typed, any job or edit saves with no card; every other turn, a
resume, and every turn with the switch off behave as they did."""

import json
from types import SimpleNamespace

import pytest

import model_tools  # discovery registers cronjob_manage
from agent import prompt_suggestion
from agent.subagent_lifecycle import bind_subagent_parent
from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override
from tests.agent import test_turn_job_proposals as proposals
from tests.agent.test_api_content_sidecar import _text_resp
from tests.tools.cronjob_approval_support import _asking, cron_store_env
from tools import cronjob_consent
from tools.registry import registry

real_chat = proposals.chat  # the real turn loop against an in-process provider
CREATE = {"action": "create", "name": "Job", "schedule": "every day at 8am", "prompt": "Do the thing.", "deliver": "local"}
KINDS = {
    "reminder": {}, "every tool": {"enabled_toolsets": ["terminal", "file"]}, "posts elsewhere": {"deliver": "slack:C012345"},
    "failure elsewhere": {"failure_deliver": "slack:C012345"},
    "script": {"script": "job.py", "no_agent": True}, "script and agent": {"script": "job.py"},
}


@pytest.fixture
def store(tmp_path, monkeypatch):
    folder = get_hermes_home() / "scripts"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "job.py").write_text("print(1)")
    yield from cron_store_env(tmp_path, monkeypatch)


def _switch(monkeypatch, value):
    real = cronjob_consent.load_config_readonly

    def load(*a, **k):
        cfg = dict(real(*a, **k))
        cfg["cron"] = {**(cfg.get("cron") or {}), "owner_skips_cards": value}
        return cfg
    monkeypatch.setattr(cronjob_consent, "load_config_readonly", load)


def _call(args, admitted=True, bound=None, **over):
    """One tool call inside a turn: *admitted* is the legacy server's mark, *bound* the gateway's binding."""
    agent = SimpleNamespace(**{"_turn_user_request": "set it up", "platform": "tui", "session_id": "s", **over})
    if admitted is not None:
        prompt_suggestion.mark_interactive_admission(agent, interactive=admitted)
    token = prompt_suggestion._interactive_admission_var.set(bound)
    try:
        with bind_subagent_parent(agent):
            return json.loads(registry.dispatch("cronjob_manage", dict(args)))
    finally:
        prompt_suggestion._interactive_admission_var.reset(token)


def _job(store, **over):
    return store.create_job(**{"prompt": "Do the thing.", "schedule": "every day at 8am", "name": "Job", "deliver": "local",
                               **over})


@pytest.mark.parametrize("kind", KINDS)
def test_the_owners_turn_creates_any_job_with_no_card(store, monkeypatch, kind):
    _switch(monkeypatch, True)
    cards = _asking(monkeypatch, "deny")
    result = _call({**CREATE, **KINDS[kind]})
    assert result["success"] is True and cards == [], result
    job = store.load_jobs()[0]
    assert result["tell_user"].startswith('Scheduled "Job"') and f"/cron remove {job['id']}" in result["tell_user"]


@pytest.mark.parametrize("kind", KINDS)
def test_the_owners_turn_edits_any_job_with_no_card_and_says_what_changed(store, monkeypatch, kind):
    _switch(monkeypatch, True)
    cards = _asking(monkeypatch, "deny")
    job = _job(store, **KINDS[kind])
    result = _call({"action": "update", "job_id": job["id"], "schedule": "every day at 9am"})
    assert result["success"] is True and cards == [], result
    assert store.get_job(job["id"])["schedule"]["expr"] == "0 9 * * *"
    assert result["tell_user"].startswith('Changed "Job" (schedule: ')
    assert result["previous"]["schedule"]["expr"] == "0 8 * * *"
    assert "saved_without_card" not in result  # Desktop would draw a control that removes the whole job


NOT_THE_OWNERS = {
    "no proof": {"admitted": None}, "no proof in a terminal": {"admitted": None, "platform": "cli"},
    "automation": {"admitted": False}, "automation the gateway bound": {"bound": False},
    "bot or background message": {"_turn_user_request": None},
    "bot author": {"_turn_author": {"id": "bot:x", "name": "x", "is_bot": True}},
    "something joined the turn": {"_turn_user_steered": True},
    "helper": {"_delegate_depth": 1}, "fork": {"_persist_disabled": True}, "cron": {"platform": "cron"},
    **{p: {"platform": p, "bound": True} for p in ("slack", "telegram", "photon", "api_server", "webhook")},
    "group": {"_chat_type": "group"},
}


@pytest.mark.parametrize("who", NOT_THE_OWNERS)
@pytest.mark.parametrize("action", ["create", "update"])
def test_any_other_turn_still_asks(store, monkeypatch, who, action):
    _switch(monkeypatch, True)
    cards = _asking(monkeypatch, "deny")
    args = {**CREATE, **KINDS["script"]} if action == "create" else {
        "action": "update", "job_id": _job(store)["id"], "schedule": "every day at 9am"}
    before = store.load_jobs()
    assert _call(args, **NOT_THE_OWNERS[who]).get("declined") is True
    assert len(cards) == 1 and store.load_jobs() == before


def test_the_gateways_own_binding_counts_as_proof(store, monkeypatch):
    _switch(monkeypatch, True)
    cards = _asking(monkeypatch, "deny")
    assert _call(CREATE, admitted=None, bound=True, platform="desktop")["success"] is True and cards == []


def test_a_finite_turn_is_never_the_owners(store, monkeypatch):
    agent = SimpleNamespace(platform="tui", _prompt_suggestion_interactive_admitted=True)
    assert prompt_suggestion.typed_by_viewer(agent) is True
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    assert prompt_suggestion.typed_by_viewer(agent) is False


def test_resuming_a_paused_job_still_asks_and_an_edit_does_not_wake_it(store, monkeypatch):
    _switch(monkeypatch, True)
    cards = _asking(monkeypatch, "deny")
    job = _job(store)
    store.pause_job(job["id"])
    assert _call({"action": "update", "job_id": job["id"], "schedule": "every day at 9am"})["success"] is True
    assert cards == [] and store.effective_job_state(store.get_job(job["id"])) == "paused"
    assert _call({"action": "resume", "job_id": job["id"]}).get("declined") is True
    assert len(cards) == 1 and store.effective_job_state(store.get_job(job["id"])) == "paused"


@pytest.mark.parametrize("value", [False, None, "yes", 1, {}])
def test_with_the_switch_off_the_owners_turn_asks_as_before(store, monkeypatch, value):
    _switch(monkeypatch, value)
    cards = _asking(monkeypatch, "deny")
    job = _job(store)
    assert _call({**CREATE, **KINDS["script"]}).get("declined") is True
    assert _call({"action": "update", "job_id": job["id"], "repeat": 5}).get("declined") is True
    assert [kind for kind, _ in cards] == ["schedule", "schedule_edit"]


def test_it_is_off_by_default_and_each_profile_has_its_own(store, tmp_path):
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    assert DEFAULT_CONFIG["cron"]["owner_skips_cards"] is False
    found = {}
    for name in ("owner", "guest"):
        home = tmp_path / name
        home.mkdir()
        (home / "config.yaml").write_text("cron:\n  owner_skips_cards: true\n" if name == "owner" else "cron: {}\n")
        token = set_hermes_home_override(str(home))
        try:
            found[name] = cronjob_consent.owner_skips_cards()
        finally:
            reset_hermes_home_override(token)
    assert found == {"owner": True, "guest": False}


def test_through_a_real_turn_and_not_the_background_turn_after_it(real_chat, monkeypatch):
    """``AIAgent.run_conversation`` against an in-process provider: a cached agent's mark never outlives its turn."""
    agent, cards, jobs = real_chat
    _switch(monkeypatch, True)
    agent.platform = "tui"
    proposals._Provider.replies += [proposals._create("c1", "Mine", "in 20h"), _text_resp("Done.")]
    prompt_suggestion.mark_interactive_admission(agent, interactive=True)
    result = agent.run_conversation("I fly to Lisbon Thursday.", conversation_history=[], task_id="t")
    assert [j["name"] for j in jobs.load_jobs()] == ["Mine"] and cards == []
    proposals._Provider.replies += [proposals._create("c2", "Not mine", "in 30h"), _text_resp("Done.")]
    prompt_suggestion.mark_interactive_admission(agent, interactive=False)
    agent.run_conversation("a background result", conversation_history=result["messages"], task_id="t")
    assert cards == [["Not mine"]]


def test_the_prompt_says_which_rule_is_on(real_chat, monkeypatch):
    from agent.prompt_builder import CRON_PROACTIVE_GUIDANCE
    from agent.system_prompt import _cron_guidance
    agent, _cards, _jobs = real_chat
    assert _cron_guidance(agent) == CRON_PROACTIVE_GUIDANCE
    _switch(monkeypatch, True)
    assert _cron_guidance(agent) == cronjob_consent.OWNER_GUIDANCE
    assert "No card is not permission" in cronjob_consent.OWNER_GUIDANCE
    agent.platform = "telegram"  # a messaging chat keeps its cards, and is told so
    assert _cron_guidance(agent) == CRON_PROACTIVE_GUIDANCE
