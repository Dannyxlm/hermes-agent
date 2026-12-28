"""A heartbeat decision pushes deterministically: cron bot-chat admits output that opens with
``[NEEDS YOU]`` as ``notification_category="attention"`` (gateway/session_home_alert), so the alert
no longer depends on Home Ava repeating the marker. Only the producer edge sets it."""
import json

import pytest

from cron.scheduler_delivery import _deliver_to_bot_chat, bot_chat_notification_category


@pytest.mark.parametrize(("content", "for_failure", "category"), [
    ("[NEEDS YOU] Staged | ready for your decision", False, "attention"),
    ("  \n[needs you] lower case after whitespace", False, "attention"),
    ("Routine report. Nothing needs you.", False, "result"),
    ("Summary first.\n[NEEDS YOU] quoted later is prose", False, "result"),
    ("[NEEDS YOU] a failure notice stays diagnostic", True, "diagnostic"),
    ("boom", True, "diagnostic"),
    (None, False, "result"),
])
def test_category_is_read_from_the_raw_output(content, for_failure, category):
    assert bot_chat_notification_category(content, for_failure=for_failure) == category


def _live(monkeypatch, tmp_path, seen, *, echo=True):
    from bots import live_delivery as mailbox
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    def fake_deliver(home, owner, message, *, delivery_id, notification_category="result", presentation=None):
        seen.append((message, notification_category))
        receipt = {"status": "settled", "message": message, "delivery_id": delivery_id}
        if echo and notification_category != "result":
            receipt["notification_category"] = notification_category
        return receipt

    monkeypatch.setattr(mailbox, "find_canonical_live_owner", lambda home: {"session_id": "local-bot"})
    monkeypatch.setattr(mailbox, "deliver_to_live_owner", fake_deliver)
    monkeypatch.setattr("gateway.warning_notifications.warning_notifications_enabled", lambda *a, **k: True)


def test_a_marked_heartbeat_round_is_admitted_as_attention(tmp_path, monkeypatch):
    seen = []
    _live(monkeypatch, tmp_path, seen)
    job = {"id": "6a968467439b", "name": "Ava heartbeat", "execution_id": "r1"}
    assert _deliver_to_bot_chat(job, "[NEEDS YOU] Staged | ready for your decision\nA. draft", "") is None
    assert _deliver_to_bot_chat(dict(job, execution_id="r2"), "Routine round, nothing staged.", "") is None
    assert _deliver_to_bot_chat(dict(job, execution_id="r3"), "[NEEDS YOU] job crashed", "", for_failure=True) is None
    assert [category for _, category in seen] == ["attention", "result", "diagnostic"]
    # The wrapper is unchanged: the category, not the text, carries the decision.
    assert seen[0][0].startswith('[Cronjob "Ava heartbeat" output')


def test_a_receipt_with_another_category_is_a_conflict_not_a_delivery(tmp_path, monkeypatch):
    seen = []
    _live(monkeypatch, tmp_path, seen, echo=False)  # an owner that dropped the category
    outcome = _deliver_to_bot_chat({"id": "j", "name": "n", "execution_id": "r1"}, "[NEEDS YOU] x", "")
    assert outcome is not None and "different payload" in outcome


def test_a_deferred_marked_round_drains_as_attention(tmp_path, monkeypatch):
    """A round parked while the gateway was down still pushes when the drain admits it."""
    import cron.bot_chat_legacy as legacy
    from bots import live_delivery as mailbox

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "state.db").write_text("")
    job = {"id": "6a968467439b", "name": "Ava heartbeat", "execution_id": "r1"}
    keys = ("a" * 64, "b" * 64, "c" * 64)
    legacy.defer(keys[0], job, "[NEEDS YOU] Staged", tmp_path, for_failure=False)
    legacy.defer(keys[1], job, "Routine round", tmp_path, for_failure=False)
    legacy.defer(keys[2], job, "[NEEDS YOU] crash notice", tmp_path, for_failure=True)
    admitted = {}

    def fake_deliver(home, owner, message, *, delivery_id, notification_category="result", presentation=None):
        admitted[delivery_id] = notification_category
        return {"status": "queued", "message": message, "delivery_id": delivery_id}

    monkeypatch.setattr(mailbox, "find_canonical_live_owner", lambda home: {"session_id": "bot"})
    monkeypatch.setattr(mailbox, "deliver_to_live_owner", fake_deliver)
    monkeypatch.setattr("gateway.warning_notifications.warning_notifications_enabled", lambda *a, **k: True)
    root = tmp_path / "cron" / "bot_chat_pending"
    for key in keys:
        path = root / f"{key}.json"
        record = json.loads(path.read_text())
        assert legacy._dispose(path, record) is True
    assert admitted == {keys[0]: "attention", keys[1]: "result", keys[2]: "diagnostic"}
