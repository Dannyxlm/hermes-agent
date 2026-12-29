"""``cron.owner_skips_cards``: on a turn the owner typed, any job or edit saves with no card; every other turn, a
resume, and every turn with the switch off behave as they did."""

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

import model_tools  # discovery registers cronjob_manage
from agent import prompt_suggestion
from agent.interrupt_control import begin_turn_steering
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


def _call(args, admitted=True, bound=None, typed=False, **over):
    """One tool call inside a turn: *admitted* is the legacy server's mark, *bound* and *typed* the gateway's."""
    agent = SimpleNamespace(**{"_turn_user_request": "set it up", "platform": "tui", "session_id": "s", **over})
    if admitted is not None:
        prompt_suggestion.mark_interactive_admission(agent, interactive=admitted)
    token = prompt_suggestion._interactive_admission_var.set(bound)
    typed_token = prompt_suggestion._owner_typed_var.set(typed)
    try:
        with bind_subagent_parent(agent):
            return json.loads(registry.dispatch("cronjob_manage", dict(args)))
    finally:
        prompt_suggestion._owner_typed_var.reset(typed_token)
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
    "something unproven joined the turn": {"_turn_user_steered": True, "_turn_steers_owner_typed": False},
    "a proven follow-up to a turn that is not": {"admitted": False, "_turn_user_steered": True, "_turn_steers_owner_typed": True},
    "helper": {"_delegate_depth": 1}, "fork": {"_persist_disabled": True}, "cron": {"platform": "cron"},
    **{p: {"platform": p, "bound": True, "typed": True} for p in ("slack", "telegram", "photon", "api_server", "webhook")},
    "a viewer the gateway could not show is the owner": {"bound": True},
    "bot author the gateway missed": {"bound": True, "typed": True, "_turn_author": {"id": "bot:x", "is_bot": True}},
    "side task": {"bound": True, "typed": True, "side_agent": True},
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


BOT = {"id": "bot:x", "name": "x", "is_bot": True}
SUBMITS = {  # what each client or producer sends the gateway -> whether the owner typed it
    "typed": ({}, True), "typed in the TUI": ({"clarify_batch": True}, True),
    "cron wake": ({"finite": True}, False), "thread brief": ({"finite": True, "turn_author": BOT}, False),
    "bot, not finite": ({"turn_author": BOT}, False),
    "another person": ({"turn_author": {"id": "cli:alice", "name": "Alice", "is_bot": False}}, False),
    "voice": ({"voice_turn": True}, False), "hidden": ({"display_kind": "hidden"}, False),
    "live voice": ({"surface": "voice-live", "voice_context": "User: hi", "clarify_batch": True}, False),
    "spoken aside": ({"voice_aside": {"spoken": True, "mode": "live"}}, False), "from the HUD": ({"surface": "hud"}, True),
}


@pytest.mark.asyncio
async def test_through_the_gateways_admission_and_turn_runner(tmp_path, monkeypatch):
    """Real admission rows, claimed and run by the real ``TurnRunner``, which names an author on every turn."""
    from gateway.session_controls import AuthorityConnection
    from tests.gateway import test_local_viewer_events_submit as viewer
    from tests.gateway.test_surface_admission import _authority
    seen, authors = {}, {}

    class Agent(viewer._RecordingAgent):
        def run_conversation(self, message, **kwargs):
            self.platform, self._turn_author = "tui", kwargs.get("turn_author")
            seen[rid], authors[rid] = prompt_suggestion.typed_by_viewer(self), self._turn_author
            return super().run_conversation(message, **kwargs)

    async def answer(event):
        await asyncio.to_thread(viewer._run_turn, viewer._gateway_runner())
        return "ok"
    monkeypatch.setattr(viewer, "_RecordingAgent", Agent)
    authority = await _authority(tmp_path, monkeypatch, answer)
    connection = AuthorityConnection(authority, object(), {"user_id": "owner"})
    # The fixture's chat names no owner; the signed-in person is the owner of this one.
    authority.sessions["s"].source.user_id = connection.actor.subject
    try:
        await connection.dispatch({"id": 1, "method": "session.resume", "params": {"session_id": "s"}})
        for rid, (extra, _) in SUBMITS.items():
            reply = await connection.dispatch({"id": 2, "method": "prompt.submit", "params": {
                "session_id": "s", "submission_id": rid, "text": rid, **extra}})
            assert "result" in reply, (rid, reply)
            await authority.sessions["s"].task
    finally:
        await connection.close()
    assert seen == {rid: typed for rid, (_, typed) in SUBMITS.items()}
    assert authors["typed"]["is_bot"] is False  # the stand-in turn really carried one
    assert prompt_suggestion._owner_typed_var.get() is False


@pytest.mark.asyncio
async def test_a_steer_left_over_when_the_turn_ends_does_not_run_as_the_owners(tmp_path, monkeypatch):
    """The real ``GatewayRunner._run_agent`` runs a late steer as a second turn inside the same admission."""
    from gateway.config import Platform
    from gateway.session import SessionSource
    from gateway.session_controls import AuthorityConnection
    from tests.gateway.test_queued_followup_processing_hooks import HookRecordingAdapter, _install_fake_agent, _make_runner
    from tests.gateway.test_surface_admission import _authority
    runs = []

    class Agent:
        def __init__(self, **kwargs):
            self.tools, self.platform = [], "tui"

        def run_conversation(self, message, conversation_history=None, task_id=None, **kwargs):
            self._turn_author = kwargs.get("turn_author")
            runs.append(prompt_suggestion.typed_by_viewer(self))
            late = {"pending_steer": "someone's late words"} if len(runs) == 1 else {}
            return {"final_response": "ok", "messages": [], "api_calls": 1, **late}
    _install_fake_agent(monkeypatch, tmp_path, Agent)
    runner = _make_runner(HookRecordingAdapter())
    local = SessionSource(platform=Platform.LOCAL, chat_id="c", user_id="owner", chat_type="dm")

    async def answer(event):
        await runner._run_agent(message=event.text, context_prompt="", history=[], source=local, session_id="s1",
                                session_key="agent:main:local:dm:c")
        return "ok"
    authority = await _authority(tmp_path, monkeypatch, answer)
    connection = AuthorityConnection(authority, object(), {"user_id": "owner"})
    authority.sessions["s"].source.user_id = connection.actor.subject
    try:
        await connection.dispatch({"id": 1, "method": "session.resume", "params": {"session_id": "s"}})
        await connection.dispatch({"id": 2, "method": "prompt.submit", "params": {
            "session_id": "s", "submission_id": "r1", "text": "typed"}})
        await authority.sessions["s"].task
    finally:
        await connection.close()
    assert runs == [True, False]


TYPED, SPOKEN = ("typed", {}), ("typed", {"voice_turn": True})
DIRECT = ("session.steer", {"surface": "desktop"})  # what a Desktop that marks typed text sends
FOLLOW_UPS = {  # what joins the owner's running turn, in order -> whether it is still all the owner's typing
    "his own": ([TYPED], True), "two of his own": ([TYPED, TYPED], True), "from the TUI": ([("typed", {"clarify_batch": True})], True),
    "spoken": ([SPOKEN], False), "live voice": ([("typed", {"surface": "voice-live"})], False),
    "another person's": ([("operator", {})], False),
    "a steer with no stored row": ([("session.steer", {})], False),
    "a redirect with no stored row": ([("session.redirect", {})], False),
    "his own, then another person's": ([TYPED, ("operator", {})], False),
    "spoken, then his own": ([SPOKEN, TYPED], False),
    "no stored row, then his own": ([("session.steer", {}), TYPED], False),
    **{f"typed in the {surface}, sent as {verb}": ([(verb, {"surface": surface})], True)
       for verb in ("session.steer", "session.redirect") for surface in ("desktop", "tui", "cli")},
    "typed, then a hidden note": ([DIRECT, ("session.steer", {})], False),
    "a hidden note, then typed": ([("session.steer", {}), DIRECT], False),
    "spoken, sent as a redirect": ([("session.redirect", {**DIRECT[1], "voice_aside": {"spoken": True, "mode": "live"}})], False),
    "another person's direct steer": ([("operator session.steer", DIRECT[1])], False),
    "a direct steer from a chat it is not attached to": ([("detached session.steer", DIRECT[1])], False),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("during", ["tools", "a model request"])
@pytest.mark.parametrize("name", FOLLOW_UPS)
async def test_a_follow_up_keeps_the_owners_turn_only_when_it_is_proven_his(store, tmp_path, monkeypatch, name, during):
    """Real admissions and direct corrections sent through the real gateway verbs into the real steer seam; then the job tool asks, or not."""
    from gateway.session_contract import SessionActor, Submission
    from gateway.session_controls import AuthorityConnection
    from hermes_cli.goals import GoalState
    from tests.gateway import test_prompt_queued_transfer as transfer
    follow_ups, his = FOLLOW_UPS[name]
    db, authority = transfer._authority(tmp_path, monkeypatch)
    transfer.interactive(authority.persistence)
    turn, agent, request = transfer.Turn(monkeypatch), transfer.BufferedAgent(), threading.Event()
    vars(turn)["agent"] = agent
    vars(agent).update(
        _model_request_active=request, _execution_thread_id=None, _interrupt_requested=False, _executing_tools=during == "tools",
        _pending_redirect_lock=threading.Lock(), _pending_redirect=None, _active_children_lock=threading.Lock(), _active_children=[],
        quiet_mode=True, _turn_user_request="set it up", platform="tui", session_id="s")
    prompt_suggestion.mark_interactive_admission(agent, interactive=True)
    begin_turn_steering(agent)
    operator = SessionActor("other", "owned", frozenset({"session:submit", "session:control", "session:operator"}), "cli")
    with db:
        await transfer._submit(authority, "running")
        await asyncio.wait_for(turn.claimed.wait(), 30)
        connection = transfer._connection(authority)
        senders = {"": connection, "detached ": AuthorityConnection(authority, object(), {"user_id": "human"}),
                   "operator ": AuthorityConnection(authority, object(), {"user_id": "other"}, operator=True)}
        authority.sessions["s"].source.user_id = connection.actor.subject
        owner = SessionActor(connection.actor.subject, "owned", transfer.ACTOR.capabilities, "cli")
        senders["operator "].subscriptions["s"] = "attached"
        try:
            if during == "a model request":  # a running goal yields: the queued row redirects the request
                request.set()
            for i, (how, extra) in enumerate(follow_ups):
                authority.persistence.state_meta.set("goal:s", GoalState("build").to_json())
                if "session." in how:
                    sender, verb = how.split("session.")
                    generation = authority._handle(transfer.REF).execution_generation
                    sent = {"text": "more", "execution_generation": generation, **extra}
                    reply = await transfer._call(senders[sender], f"session.{verb}", **sent)
                    assert reply["result"]["status"] in ("queued", "redirected"), reply
                    for claim in ({"owner_typed": True}, {"surface": "voice-live"}, {"surface": ["desktop"]}):
                        refused = await transfer._call(senders[sender], f"session.{verb}", **{**sent, **claim})
                        assert "error" in refused, claim  # a client cannot say whose it is, only where it was typed
                    continue
                actor = operator if how == "operator" else owner
                row = await authority.submit(actor, Submission(
                    request_id=f"f{i}", ref=transfer.REF, payload={"text": "more", **extra}, intent="queue"))
                reply = await transfer._call(connection, "prompt.steer_queued", admission_id=row.admission_id)
                assert "error" not in reply, reply
            assert agent._turn_user_steered is True and agent._has_pending_redirect() is (during != "tools")
            _switch(monkeypatch, True)
            cards = _asking(monkeypatch, "deny")
            with bind_subagent_parent(agent):
                result = json.loads(registry.dispatch("cronjob_manage", {**CREATE, **KINDS["every tool"]}))
        finally:
            turn.release.set()
            await transfer._drained(authority)
    assert (result.get("success") is True, len(cards), len(store.load_jobs())) == ((True, 0, 1) if his else (False, 1, 0)), result


@pytest.mark.parametrize("proof", [{"owner_typed": True}, {}, {"owner_typed": "yes"}])
def test_a_follow_up_codex_takes_natively_or_before_the_loop_needs_the_proof_too(real_chat, monkeypatch, proof):
    agent, cards, _jobs = real_chat
    his = proof.get("owner_typed") is True
    begin_turn_steering(agent)
    with monkeypatch.context() as codex:
        codex.setattr(agent, "api_mode", "codex_app_server")
        codex.setattr(agent, "_codex_session", SimpleNamespace(request_steer=lambda text: True), raising=False)
        assert agent.redirect("more", ticket="a", **proof) is True
    assert agent._turn_user_steered is True and agent._turn_steers_owner_typed is his

    _switch(monkeypatch, True)
    agent.platform = "tui"
    assert agent.steer("more", ticket="b", **proof) is True  # buffered before the turn starts
    proposals._Provider.replies += [proposals._create("c1", "Mine", "in 20h"), _text_resp("Done.")]
    prompt_suggestion.mark_interactive_admission(agent, interactive=True)
    agent.run_conversation("I fly to Lisbon Thursday.", conversation_history=[], task_id="t")
    assert cards == ([] if his else [["Mine"]])


def test_a_hidden_or_authored_row_is_not_the_owners_typing():
    from gateway.session_operator import owner_typed_input
    row = {"admission_id": "a", "seq": 1, "request_id": "r1", "payload": {"text": "hi"}}
    assert owner_typed_input(row, None) and not owner_typed_input(row, BOT)
    for kind in ("hidden", "internal_notification"):
        assert not owner_typed_input({**row, "payload": {"text": "hi", "display_v1": {"kind": kind}}}, None)
    assert not owner_typed_input({**row, "payload": {"text": "hi", "api_turn_v1": {}}}, None)


@pytest.mark.parametrize("params, typed", [
    ({}, True), ({"voice_turn": True}, False), ({"surface": "voice-live"}, False),
    ({"voice_aside": {"spoken": True, "mode": "live"}}, False)])
def test_the_legacy_server_marks_only_typed_submits(monkeypatch, params, typed):
    from tui_gateway import server
    sent = {}
    monkeypatch.setattr(server, "_dispatch_submit_isolated", lambda *a, **k: sent.update(k) or {"result": {}})
    monkeypatch.setattr(server, "_invalidate_gateway_caches", lambda *a: None)
    server._dispatch_admitted_submit("1", "sid", {}, params, "hi", None, None, None, None, None, None, True, None, {}, None)
    assert sent["interactive_submit"] is typed


def test_a_claim_is_the_owners_only_when_every_row_in_it_is():
    from gateway.session_operator import typed_by_owner
    from gateway.session_queue_batch import compile_claim
    typed = {"admission_id": "a", "seq": 1, "request_id": "r1", "payload": {"text": "hi"}}
    result = {"admission_id": "b", "seq": 2, "request_id": "r2", "payload": {
        "text": "done", "local_automation_v1": {"identity": ["completion", "p", 1]}}}

    def claim(*rows):
        return dict(compile_claim(rows[0], list(rows)), batch_rows=list(rows[1:]))
    assert typed_by_owner(typed) and typed_by_owner(claim(typed, {**typed, "admission_id": "c"}))
    assert not typed_by_owner(claim(typed, result)) and not typed_by_owner(claim(result, typed))
    assert not typed_by_owner({**typed, "request_id": "hosted:x"})
    for field in ("finite", "unattended", "local_operator_v1", "kanban_card_v1"):
        assert not typed_by_owner({**typed, "payload": {"text": "hi", field: True}}), field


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
