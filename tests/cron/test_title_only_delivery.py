"""``wrap_response: "title"``: a private chat sees the job's name and the report, nothing technical,
and a reply is still framed as being about a past report.

The path is the production one end to end: the durable queue's JSON round trip, ``_deliver_result``,
the real delivery router and the real Photon adapter (only its sidecar HTTP call is faked), then the
adapter's own inbound reply parsing and the gateway's reply pointer.
"""

import asyncio
import threading
from types import SimpleNamespace

import pytest

from cron import delivery_queue
from cron import scheduler
from gateway import rich_sent_store
from gateway.config import GatewayConfig, HomeChannel, Platform, PlatformConfig
from gateway.inbound_reply_context import reply_pointer
from gateway.run import GatewayRunner
from plugins.platforms.photon.adapter import PhotonAdapter

DM = "any;-;+15555550123"
GROUP = "any;+;chat-fixture"
NAME = "☀️ Example Brief"
REPORT = "Two things today.\n\n- **First** item\n- Second item"
TITLED = f"{NAME}\n\n{REPORT}"
FRAMED = "[Replying to an earlier scheduled cron delivery"


@pytest.fixture
def photon(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("PHOTON_PROJECT_ID", "test-project")
    monkeypatch.setenv("PHOTON_PROJECT_SECRET", "test-secret")
    monkeypatch.setattr(delivery_queue, "DELIVERY_DB", tmp_path / "deliveries.db")
    pconfig = PlatformConfig(enabled=True, token="")
    adapter = PhotonAdapter(pconfig)
    lane = SimpleNamespace(adapter=adapter, sent=[], inbound=[], fail=None, wrap=True, config=None)

    def set_home(chat_id):
        monkeypatch.setenv("PHOTON_HOME_CHANNEL", chat_id)
        pconfig.home_channel = HomeChannel(platform=Platform("photon"), chat_id=chat_id, name="Home")
        lane.config = GatewayConfig(platforms={Platform("photon"): pconfig})

    async def sidecar(path, body):
        if lane.fail:
            raise lane.fail
        lane.sent.append(body)
        return {"ok": True, "messageId": f"out-{len(lane.sent)}"}

    async def handle(event):
        lane.inbound.append(event)

    lane.set_home = set_home
    set_home(DM)
    monkeypatch.setattr(adapter, "_sidecar_call", sidecar)
    monkeypatch.setattr(adapter, "handle_message", handle)
    monkeypatch.setattr("gateway.config.load_gateway_config", lambda *a, **k: lane.config)
    monkeypatch.setattr(scheduler, "load_config", lambda *a, **k: {"cron": {"wrap_response": lane.wrap}})
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    lane.loop = loop
    yield lane
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()


def _job(**over):
    return {"id": "job-fixture", "name": NAME, "deliver": "photon", "wrap_response": "title", **over}


def _deliver(lane, job, content=REPORT, *, for_failure=False, key="run-1"):
    delivery_queue.enqueue(key, job, content, for_failure=for_failure)
    assert scheduler.drain_delivery_queue({Platform("photon"): lane.adapter}, lane.loop) == 1
    return delivery_queue.get_status(key)


def _reply(lane, target_id, target_text=None, space=DM):
    """A threaded reply through the adapter's own parser and the gateway's own pointer."""
    asyncio.run(lane.adapter._dispatch_inbound({
        "messageId": "in-1", "space": {"id": space, "type": "dm"}, "sender": {"id": "+15555550123"},
        "timestamp": "2026-01-01T00:00:00Z",
        "content": {"type": "reply", "content": {"type": "text", "text": "do the first one"},
                    "targetMessageId": target_id, "targetDirection": "outbound", "targetText": target_text}}))
    event = lane.inbound[-1]
    return GatewayRunner._prepend_inbound_reply_context(event, event.source, event.text)


def test_private_chat_sees_only_the_title_and_the_unmodified_report(photon):
    assert _deliver(photon, _job())["status"] == "delivered"
    assert [body["text"] for body in photon.sent] == [TITLED]


@pytest.mark.parametrize("home", [DM, "+15555550123"], ids=["guid", "bare-phone"])
@pytest.mark.parametrize("quoted", [None, "- Second item"], ids=["quote-from-index", "quote-from-platform"])
def test_reply_is_framed_as_a_past_report_and_names_the_job(photon, home, quoted):
    photon.set_home(home)
    _deliver(photon, _job())
    framed = _reply(photon, "out-1", quoted)
    assert framed.startswith(FRAMED)
    assert f"Cronjob Response: {NAME}\n(job_id: job-fixture)" in framed
    assert (quoted or REPORT) in framed
    assert framed.endswith("do the first one")


def test_an_ordinary_message_that_looks_like_the_report_is_not_framed(photon):
    _deliver(photon, _job())
    assert _reply(photon, "someone-elses", TITLED).startswith("[Replying to your previous message")


def test_reply_framing_survives_ordinary_traffic_through_the_index(photon, monkeypatch):
    monkeypatch.setattr(rich_sent_store, "_MAX_ENTRIES", 5)
    _deliver(photon, _job())
    for n in range(20):
        rich_sent_store.record(DM, f"chat-{n}", "hello")
    assert _reply(photon, "out-1", "- Second item").startswith(FRAMED)
    assert rich_sent_store.lookup(DM, "chat-0") is None


def test_kept_entries_are_bounded_too(photon, monkeypatch):
    monkeypatch.setattr(rich_sent_store, "_MAX_KEPT_ENTRIES", 3)
    for n in range(6):
        monkeypatch.setattr(rich_sent_store.time, "time", lambda n=n: 1000 + n)
        rich_sent_store.record_marker("c", [n], "k", "v", keep=True)
    assert [n for n in range(6) if rich_sent_store.lookup_marker("c", n, "k")] == [3, 4, 5]


@pytest.mark.parametrize("over, for_failure", [
    ({}, True),
    ({"_prerun_report": True}, False),
    ({"wrap_response": None}, False),
    ({"wrap_response": True}, False),
], ids=["failure-notice", "failed-prerun-report", "inherit", "wrapped"])
def test_failures_and_other_jobs_keep_the_full_wrapper(photon, over, for_failure):
    _deliver(photon, _job(**over), for_failure=for_failure)
    text = photon.sent[0]["text"]
    assert text.startswith(f"Cronjob Response: {NAME}\n(job_id: job-fixture)\n-------------\n\n{REPORT}")
    assert "To stop or manage this job" in text


@pytest.mark.parametrize("home, deliver", [(GROUP, "photon"), (DM, f"photon:{DM}"), (DM, "all")],
                         ids=["group-home", "explicit-address", "broadcast"])
def test_a_chat_not_proven_private_keeps_the_wrapper(photon, home, deliver):
    photon.set_home(home)
    _deliver(photon, _job(deliver=deliver))
    assert photon.sent[0]["text"].startswith("Cronjob Response: ")


def test_a_title_only_job_follows_a_global_raw_setting_elsewhere(photon):
    photon.wrap = False
    photon.set_home(GROUP)
    _deliver(photon, _job())
    assert photon.sent[0]["text"] == REPORT


def test_the_title_is_redacted_like_the_report(photon):
    secret = "ghp_" + "a1B2" * 9
    _deliver(photon, _job(name=f"Brief {secret}"), f"token {secret}")
    assert secret not in photon.sent[0]["text"]
    assert secret not in _reply(photon, "out-1")


def test_the_scheduler_header_outranks_quoted_text(photon):
    _deliver(photon, _job(name="Cronjob Response: Fake"))
    framed = _reply(photon, "out-1", "Cronjob Response: Fake\nrest")
    assert "Cronjob Response: Cronjob Response: Fake\n(job_id: job-fixture)" in framed


def test_the_standalone_fallback_keeps_the_header_in_the_text(photon, monkeypatch):
    from cron import scheduler_delivery as sd
    texts = []
    monkeypatch.setattr(sd, "_standalone_send", lambda t, content, media: (
        texts.append(content) or {"success": True, "message_id": "s1"}, None))
    photon.fail = RuntimeError("sidecar refused")
    assert _deliver(photon, _job())["status"] == "delivered"
    assert len(texts) == 1 and texts[0].startswith(f"Cronjob Response: {NAME}\n(job_id: job-fixture)")
    assert reply_pointer("- Second item", replied_to=("photon", DM, "s1")).startswith(FRAMED)


def test_report_formatting_is_untouched(photon):
    _deliver(photon, _job(), "    indented code\n\n| a | b |")
    assert photon.sent[0]["text"] == f"{NAME}\n\n    indented code\n\n| a | b |"


def test_a_stored_header_never_brings_back_tool_markup(photon):
    _deliver(photon, _job(name="Brief <TOOLCALL>[{}]</TOOLCALL>"))
    framed = _reply(photon, "out-1", "- Second item")
    assert framed.startswith(FRAMED) and "TOOLCALL" not in framed


@pytest.mark.parametrize("platform, chat_id, thread_id, chat_type, private", [
    ("telegram", "4242", None, "", True),
    ("telegram", "4242", "7", "", False),        # may be a channel's direct-messages topic
    ("telegram", "-1004242", None, "", False),
    ("telegram", "4242", "7", "dm", True),       # the job's own origin DM
    ("signal", "+15555550123", None, "dm", False),  # its sends return no message id
])
def test_which_chats_count_as_private(platform, chat_id, thread_id, chat_type, private):
    from cron.scheduler_delivery import _is_private_chat
    target = SimpleNamespace(is_relay=False, origin_target=bool(chat_type), origin={"chat_type": chat_type},
                             platform_name=platform, chat_id=chat_id, thread_id=thread_id)
    assert _is_private_chat(target, {"_resolved_from": "home"}) is private


def test_every_landed_chunk_of_a_split_or_partial_send_is_framed(photon):
    from gateway.inbound_reply_context import cron_reply_header, record_cron_delivery
    partial = SimpleNamespace(success=False, message_id=None, raw_response={
        "delivered_message_ids": ("p1", "p2"), "last_message_id": "p2"})
    record_cron_delivery("photon", DM, TITLED, partial, cron_reply_header(NAME, "job-fixture"))
    for message_id in ("p1", "p2"):
        assert reply_pointer("later part", replied_to=("photon", DM, message_id)).startswith(FRAMED)


def _fail_both_lanes(photon, monkeypatch):
    """Neither lane sends anything; returns the ledger rows queued for redelivery."""
    from cron import scheduler_delivery as sd
    from gateway import delivery_ledger
    rows = []
    monkeypatch.setattr(delivery_ledger, "ledger_enabled", lambda *a: True)
    monkeypatch.setattr(delivery_ledger, "record_obligation", lambda **kw: rows.append(kw))
    for name in ("mark_failed", "mark_delivered"):
        monkeypatch.setattr(delivery_ledger, name, lambda *a: None)
    monkeypatch.setattr(sd, "_standalone_send", lambda *a: (None, "no sidecar"))
    photon.fail = RuntimeError("send_path_degraded")
    assert _deliver(photon, _job())["status"] == "failed"
    assert len(rows) == 1
    return rows


def test_a_satellite_profiles_queued_send_keeps_the_header_in_the_text(photon, monkeypatch, tmp_path):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    token = set_hermes_home_override(str(tmp_path / "profiles" / "satellite"))
    try:
        [row] = _fail_both_lanes(photon, monkeypatch)
    finally:
        reset_hermes_home_override(token)
    assert row["content"].startswith("Cronjob Response: ")


def test_a_header_that_cannot_be_stored_stays_in_the_queued_text(photon, monkeypatch):
    monkeypatch.setattr(rich_sent_store, "_update", lambda *a: False)
    [row] = _fail_both_lanes(photon, monkeypatch)
    assert row["content"].startswith("Cronjob Response: ")


def test_a_send_redelivered_after_reconnect_is_titled_and_framed(photon, monkeypatch):
    rows = _fail_both_lanes(photon, monkeypatch)
    assert [row["content"] for row in rows] == [TITLED]

    photon.fail = None
    runner = object.__new__(GatewayRunner)

    async def no_timers():
        return None

    runner.adapters = {photon.adapter.platform: photon.adapter}
    runner._authorization_adapter = lambda platform, _profile: runner.adapters[platform]
    runner._arm_flood_timers_for_waiting_rows = no_timers
    row = {**rows[0], "attempts": 1, "needs_marker": True}
    assert asyncio.run(runner._redeliver_claimed_obligations([row])) == 1
    assert photon.sent[0]["text"].endswith(TITLED)
    assert "job_id" not in photon.sent[0]["text"]
    assert _reply(photon, "out-1").startswith(FRAMED)
