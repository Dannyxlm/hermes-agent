"""An approval says what it is for on the Lock Screen, without ever storing its command or a secret."""
import json

import pytest

from tests.tui_gateway.test_human_input_push import ask, enrolled as enrolled, pending_jobs  # noqa: PLC0414
from tests.tui_gateway.test_methods_mobile import mobile_home as mobile_home, peer as peer, rpc  # noqa: PLC0414
from tests.tui_gateway.test_methods_mobile_push import push_service as push_service  # noqa: PLC0414
from tests.tui_gateway.test_payment_attention_union import payment
from tui_gateway import server, server_requests
from tui_gateway.mobile_push_attention import (
    ask_detail_for_target, attention_state, input_preview_for_target, pending_projection,
)
from tui_gateway.mobile_push_payloads import (
    MAX_APNS_PAYLOAD_BYTES, AlertPreview, Scope, _apns_payload_wire_bytes, activity_payload,
)

GENERIC = "Needs your approval."
COMMAND = "rm -rf /srv/private-build --no-preserve-root"
DESCRIPTION = "recursive delete of a build folder"


def approval(**params):
    return {"request_id": "queue-1", "choices": ["once", "deny"], "command": COMMAND,
            "tool_name": "terminal", "description": DESCRIPTION, **params}


def stored(service):
    """Every durable byte a run leaves behind, sent or not."""
    return " ".join(str(tuple(row)) for table in ("outbox", "run_state")
                    for row in service.store._db.execute(f"SELECT * FROM {table}"))


def alerts(service):
    return {payload["hermex.destination"]["human_input"]["request_id"]: payload["aps"]["alert"]["body"]
            for row in pending_jobs(service) if (payload := json.loads(row["payload"]))}


def watch_activity(service, sid, scope, ids):
    """The same phone's Live Activity on the running turn."""
    from gateway.session_identity import authenticated_principal_digest
    service.store.register(
        authenticated_principal_digest({"user_id": "test-user", "provider": "test-auth"}), scope,
        installation_id=ids["installation_id"], connection_id=ids["connection_id"], kind="activity",
        token="cd" * 32, environment="production", activity_id="activity", preview_enabled=True,
        run_id=server._sessions[sid]["_mobile_push_run_id"])


def activity_state(service):
    payload = json.loads(pending_jobs(service, "activity")[-1]["payload"])
    assert _apns_payload_wire_bytes(payload) <= MAX_APNS_PAYLOAD_BYTES
    return payload["aps"]["content-state"]


def primary_target(sid):
    return attention_state(pending_projection(server._sessions[sid], sid, 0))["primary"]


def test_primary_and_later_requests_each_show_their_own_description(enrolled, push_service):
    sid, _, _ = enrolled
    first = ask(sid, "approval", approval())
    second = ask(sid, "approval", approval(request_id="queue-2", description="stop a running container"))
    assert alerts(push_service) == {first["id"]: DESCRIPTION, second["id"]: "stop a running container"}
    assert COMMAND not in stored(push_service)


def test_live_activity_carries_ask_and_summary_inside_the_budget(enrolled, push_service):
    sid, scope, ids = enrolled
    watch_activity(push_service, sid, scope, ids)
    ask(sid, "approval", approval(description="🧪 deploys " * 60, reason="🔍 because " * 60,
                                  mcp_server="release-tools", surface="mcp-trust/release-tools"))
    state = activity_state(push_service)
    assert state["alertCategory"] == "approval"  # 3.31.4 relaxes the app side; the category is never stripped
    assert state["alertSummary"].startswith("🧪 deploys")
    assert state["ask"]["title"].startswith("🧪 deploys") and len(state["ask"]["title"]) <= 80
    assert state["ask"]["where"] == "release-tools"
    assert state["ask"]["why"].startswith("🔍 because")
    assert "command" not in state["ask"]


@pytest.mark.parametrize("params,label", [
    ({"tool_name": "terminal"}, "Run a command"),
    ({"tool_name": "mcp__github__create_issue"}, "Use create issue"),
    ({"kind": "network", "host": "example.com", "tool_name": None}, "Connect to example.com"),
])
def test_an_undescribed_approval_names_its_kind_not_its_command(enrolled, push_service, params, label):
    sid, _, _ = enrolled
    frame = ask(sid, "approval", approval(description="", **params))
    assert alerts(push_service) == {frame["id"]: label}
    assert COMMAND not in stored(push_service)


def test_a_description_that_repeats_the_command_is_not_stored(enrolled, push_service):
    sid, _, _ = enrolled
    frame = ask(sid, "approval", approval(description=f"Allow `{COMMAND}`?", reason=f"Needs {COMMAND} first"))
    assert alerts(push_service) == {frame["id"]: "Run a command"}
    assert COMMAND not in stored(push_service)


@pytest.mark.parametrize("limit", [80, 240])
def test_secrets_are_redacted_before_the_cut_and_before_storage(enrolled, push_service, limit):
    sid, scope, ids = enrolled
    watch_activity(push_service, sid, scope, ids)
    key = "ghp_" + "Zq7Rk2Xw9Lm4Tn8Vb3Hc6Jd1Pf5Gs0YaQeUi"
    # The key straddles a display limit: a cut before redaction would strand a readable half of it.
    lead = ("deploys the site " * 20)[:limit - 12].rstrip()
    ask(sid, "approval", approval(
        description=f"{lead} {key} from https://deploy:hunter2pw@ci.example/run?sig=opaque-signature-value",
        reason="see https://ci.example/run?access_token=opaque-access-value"))
    text = stored(push_service) + json.dumps(server._sessions[sid]["_mobile_push_sig"])
    for secret in (key, key[:12], "hunter2pw", "opaque-signature-value", "opaque-access-value"):
        assert secret not in text


def test_hidden_characters_cannot_hide_a_secret_from_redaction(enrolled, push_service):
    sid, _, _ = enrolled
    ask(sid, "approval", approval(description="run with DB_PASS\u200bWORD=opaque-hidden-value now"))
    assert "opaque-hidden-value" not in stored(push_service)


def test_an_unavailable_redactor_keeps_the_generic_copy(enrolled, push_service, monkeypatch):
    from agent import redact
    sid, _, _ = enrolled
    monkeypatch.setattr(redact, "redact_sensitive_text", lambda *a, **k: 1 / 0)
    frame = ask(sid, "approval", approval())
    assert alerts(push_service) == {frame["id"]: GENERIC}
    assert DESCRIPTION not in stored(push_service)


@pytest.mark.parametrize("params", [
    {"description": "PRIVATE_SENTINEL", "sensitive": True},
    {"description": "PRIVATE_SENTINEL", "risk": "sensitive"},
    {"description": "Enter your password for PRIVATE_SENTINEL"},
    {"description": "PRIVATE_SENTINEL wants an API key"},
    {"description": "PRIVATE_SENTINEL", "tool_name": "read_secret"},
    {"description": "PRIVATE_SENTINEL", "command": "Type the verification code", "surface": "mcp-elicitation/bank"},
])
def test_sensitive_and_credential_prompts_stay_generic(enrolled, push_service, params):
    sid, scope, ids = enrolled
    watch_activity(push_service, sid, scope, ids)
    frame = ask(sid, "approval", approval(**params))
    assert alerts(push_service) == {frame["id"]: GENERIC}
    assert "ask" not in activity_state(push_service)
    assert "PRIVATE_SENTINEL" not in stored(push_service)


def test_the_scanners_own_risk_copy_may_name_a_credential_path(enrolled, push_service):
    sid, _, _ = enrolled
    risk = "copy/move file into sensitive credential/SSH/shell-rc path"
    frame = ask(sid, "approval", approval(description=risk, pattern_keys=[risk]))
    assert alerts(push_service) == {frame["id"]: risk}


def test_payment_copy_is_unchanged_and_gains_no_card_detail(enrolled, push_service):
    sid, scope, ids = enrolled
    watch_activity(push_service, sid, scope, ids)
    frame = ask(sid, "approval", {**payment("shop.test"), "description": "PRIVATE_SENTINEL"})
    copy = "Approve $12.34 at shop.test? Fixture card ••1234 · 1 item"
    assert alerts(push_service) == {frame["id"]: copy}
    state = activity_state(push_service)
    assert state["alertSummary"] == copy and "ask" not in state
    assert "once" not in state["pendingInput"]["allowed_actions"]
    assert "PRIVATE_SENTINEL" not in stored(push_service)


def test_previews_off_sends_only_generic_copy(enrolled, push_service):
    sid, scope, ids = enrolled
    watch_activity(push_service, sid, scope, ids)
    refresh = {key: ids[key] for key in ("installation_id", "connection_id", "device_token", "environment")}
    ask(sid, "approval", approval(reason="PRIVATE_REASON"))  # queued while previews were still on
    assert rpc("mobile.push.refresh", **refresh, preview_enabled=False)["result"]["updated"] == 1
    ask(sid, "approval", approval(request_id="queue-2", reason="PRIVATE_REASON"))
    sent = []
    while (job := push_service.store.claim()) is not None:
        sent.append(job)
    assert {job["kind"] for job in sent} == {"alert", "activity"}
    for job in sent:
        text = json.dumps(job["payload"])
        assert DESCRIPTION not in text and "PRIVATE_REASON" not in text and COMMAND not in text
        if job["kind"] == "alert":
            assert job["payload"]["aps"]["alert"]["body"] == GENERIC
        else:
            assert not {"ask", "alertSummary"} & set(job["payload"]["aps"]["content-state"])


@pytest.mark.parametrize("params,actions", [
    ({"tool_name": "read_file", "kind": "tool", "risk": "read_only"}, {"open", "deny", "suggest", "once"}),
    ({"tool_name": "terminal"}, {"open", "deny", "suggest"}),
])
def test_describing_an_approval_never_changes_its_quick_actions(enrolled, push_service, params, actions):
    sid, scope, ids = enrolled
    watch_activity(push_service, sid, scope, ids)
    ask(sid, "approval", approval(**params))
    assert set(activity_state(push_service)["pendingInput"]["allowed_actions"]) == actions
    alert = json.loads(pending_jobs(push_service)[-1]["payload"])
    assert set(alert["hermex.destination"]["human_input"]["allowed_actions"]) == actions


@pytest.mark.parametrize("command,once", [
    ("read_file notes.md", True),
    ("read_file " + "a" * 200, False),
    ("curl -H 'Authorization: Bearer opaque-credential-value'", False),
])
def test_allow_is_never_offered_beside_an_inexact_command(command, once):
    target = {"version": 1, "request_id": "srq-1", "method": "approval", "category": "HERMEX_APPROVAL_V1",
              "expires_at": 900, "allowed_actions": ["open", "deny", "suggest", "once"]}
    preview = AlertPreview(ask="Read a file", ask_detail={"title": "Read a file", "command": command},
                           attention={"count": 1, "primary": target, "nearest_expires_at": 900})
    run = {"status": "waitingForApproval", "started_at": 50, "updated_at": 100}
    state = activity_payload(run, Scope("native", "ops", "root"), 100, preview=preview, previews=True)["aps"]["content-state"]
    assert ("once" in state["pendingInput"]["allowed_actions"]) is once
    assert {"open", "deny"} <= set(state["pendingInput"]["allowed_actions"])
    assert "once" in target["allowed_actions"]  # the request itself keeps its own eligibility


def test_only_the_current_revision_and_question_can_be_shown(enrolled, push_service):
    sid, _, _ = enrolled
    frame = ask(sid, "clarify", {"questions": [{"qid": "q1", "question": "First?"},
                                               {"qid": "q2", "question": "Second?"}]})
    session, stale = server._sessions[sid], primary_target(sid)
    assert input_preview_for_target(session, sid, stale) == "First?"
    server_requests.lock_answer(frame["id"], "q1", "yes")
    assert input_preview_for_target(session, sid, stale) == ""
    assert input_preview_for_target(session, sid, primary_target(sid)) == "Second?"
    server_requests.cancel(sid)

    ask(sid, "approval", approval())
    current = primary_target(sid)
    assert ask_detail_for_target(session, sid, current)["title"] == DESCRIPTION
    assert ask_detail_for_target(session, sid, {**current, "request_revision": 9}) is None
