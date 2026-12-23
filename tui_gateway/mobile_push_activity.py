"""Registered ActivityKit cleanup ownership, independent of ordinary outbox/lease TTLs."""
import hashlib
import json
import uuid

from .mobile_push_payloads import (
    ATTENTION, SWIFT_EPOCH, TERMINAL, AlertPreview, Scope, activity_payload, agent_name,
    attention_collapse_id, completion_summary, content_state, generic_alert,
)

ACTIVITY_SCHEMA = """
CREATE TABLE IF NOT EXISTS activity_cleanup (
 subscription_id TEXT PRIMARY KEY REFERENCES subscriptions(id) ON DELETE CASCADE,
 cleanup_until REAL NOT NULL, finished_at REAL NOT NULL DEFAULT 0,
 payload TEXT NOT NULL DEFAULT '', announced_at REAL NOT NULL DEFAULT 0,
 end_due REAL NOT NULL DEFAULT 0, completed INTEGER NOT NULL DEFAULT 0);
"""


_ATTENTION_SOUND_S = 60
_DONE_CARD_BEAT_S = 4
_DONE_CARD_NO_ALERTS_DISMISS_S = 15 * 60


def _device_event(sub, run_id, purpose):
    identity = (sub["principal"], sub["installation_id"], sub["connection_id"], sub["scope"], run_id, purpose)
    return hashlib.sha256("\0".join(identity).encode()).hexdigest()


def _reserve_alert(db, job, purpose, now):
    if purpose.startswith("attention:"):
        job = {**job, "principal": "", "connection_id": ""}
    return db.execute("INSERT OR IGNORE INTO events VALUES (?,?)",
                      (_device_event(job, job["run_id"], purpose), now)).rowcount


def _insert_job(db, sub, run_id, event_id, payload, expires, due, urgent=True):
    payload["event_id"] = hashlib.sha256(event_id.encode()).hexdigest()
    db.execute("""INSERT OR IGNORE INTO outbox
        (job_id, subscription_id, event_id, run_id, payload, urgent, collapse_id, expires_at, next_attempt, category)
        VALUES (?,?,?,?,?,?,?,?,?,'completion')""",
        (str(uuid.uuid4()), sub["id"], event_id, run_id, json.dumps(payload, separators=(",", ":")),
         int(urgent), sub["id"], expires, due))


class ActivityPushStore:
    def _register_activity_cleanup(self, db, sub, now):
        db.execute("""INSERT OR IGNORE INTO activity_cleanup (subscription_id, cleanup_until)
            VALUES (?,?)""", (sub["id"], now + 12 * 3600))

    @staticmethod
    def _activity_can_finish(db, sub, run_id, now):
        # Registration history cannot stand in for a still-addressable Done moment.
        registered = db.execute("""SELECT 1 FROM subscriptions s
            JOIN activity_cleanup c ON c.subscription_id=s.id
            WHERE s.kind='activity' AND s.principal=? AND s.installation_id=?
            AND s.connection_id=? AND s.scope=? AND s.run_id=? AND s.expires_at>?
            AND c.cleanup_until>? AND c.completed=0
            AND ((c.finished_at=0 AND s.expires_at>?) OR
                 (c.finished_at+120>? AND c.announced_at=0
                  AND json_extract(c.payload, '$.aps.content-state.status')='complete'))""",
            (sub["principal"], sub["installation_id"], sub["connection_id"], sub["scope"], run_id,
             now, now, now + 120, now)).fetchone()
        return registered is not None

    @staticmethod
    def _claim_attention_sound(db, job, now):
        """One audible attention alert per device and chat per minute; the rest are delivered silently.
        The job that took the minute keeps its sound across retries."""
        device = {**job, "principal": "", "connection_id": ""}
        taken = _device_event(device, job["event_id"], "attention-sound")
        if db.execute("SELECT 1 FROM events WHERE event_id=?", (taken,)).fetchone():
            return
        minute = _device_event(device, "", "attention-sound")
        last = db.execute("SELECT created_at FROM events WHERE event_id=?", (minute,)).fetchone()
        if last is not None and now - last[0] < _ATTENTION_SOUND_S:
            job["payload"]["aps"].pop("sound", None)
            return
        db.execute("INSERT OR REPLACE INTO events VALUES (?,?)", (minute, now))
        db.execute("INSERT INTO events VALUES (?,?)", (taken, now))

    @staticmethod
    def _device_has_completion_alerts(db, sub, now):
        row = db.execute("""SELECT 1 FROM subscriptions a WHERE a.kind='alert'
            AND a.principal=? AND a.installation_id=? AND a.scope=? AND a.environment=? AND a.expires_at>?
            AND EXISTS (SELECT 1 FROM json_each(a.categories) WHERE value='completion')
            LIMIT 1""",
            (sub["principal"], sub["installation_id"], sub["scope"], sub["environment"], now)).fetchone()
        return row is not None

    def _claim_completion_alert(self, db, job, now):
        payload = job["payload"]
        if payload.get("hermex.dismiss") or payload.get("hermex.status") == "resolved":
            return
        status = payload.get("hermex.status")
        if status in ATTENTION or (status == "complete" and job.get("category") == "attention"):
            _reserve_alert(db, job, f"attention:{job['event_id']}", now)
            self._claim_attention_sound(db, job, now)
            return
        if status != "complete":
            return
        aps = payload["aps"]
        # Mac/Desktop-origin or quiet completions arrive silently as designed.
        if aps.get("interruption-level") == "passive":
            aps.pop("sound", None)
            return
        # The reply alert owns the single sound per finished run — never stolen by a Live Activity.
        taken_by_job = _device_event(job, job["event_id"], "done-sound")
        if db.execute("SELECT 1 FROM events WHERE event_id=?", (taken_by_job,)).fetchone():
            aps["interruption-level"] = "active"
            aps["sound"] = "default"
            return
        if _reserve_alert(db, job, "done-alert", now):
            db.execute("INSERT OR IGNORE INTO events VALUES (?,?)", (taken_by_job, now))
            aps["interruption-level"] = "active"
            aps["sound"] = "default"
        else:
            aps["interruption-level"] = "passive"
            aps.pop("sound", None)

    def _claim_attention_activity(self, db, job, now):
        aps = job["payload"]["aps"]
        aps.pop("alert", None)
        # Quiet freshness heartbeats must never emit a visible/audible alert banner.
        if ":heartbeat:" in str(job.get("event_id") or ""):
            return
        alert = db.execute("""SELECT a.* FROM subscriptions a WHERE a.kind='alert'
            AND a.principal=? AND a.installation_id=? AND a.scope=? AND a.environment=? AND a.expires_at>?
            AND EXISTS (SELECT 1 FROM json_each(a.categories) WHERE value='attention')
            ORDER BY a.expires_at DESC,a.rowid DESC LIMIT 1""",
            (job["principal"], job["installation_id"], job["scope"], job["environment"], now)).fetchone()
        if alert is None or self._foreground(db, alert):
            return
        pending_input = (aps.get("content-state") or {}).get("pendingInput")
        req_id = None
        if isinstance(pending_input, dict):
            raw_id = pending_input.get("request_id") or pending_input.get("operation_id")
            if isinstance(raw_id, str) and raw_id:
                req_id = raw_id
        req_collapse_id = attention_collapse_id(req_id) if req_id else None
        if req_collapse_id is not None:
            covered = db.execute("""SELECT 1 FROM outbox o JOIN subscriptions s ON s.id=o.subscription_id
                WHERE s.principal=? AND s.installation_id=? AND s.scope=? AND s.kind='alert' AND s.environment=?
                AND (o.event_id=? OR (o.collapse_id=?
                     AND json_extract(o.payload, '$."hermex.dismiss"') IS NULL
                     AND json_extract(o.payload, '$."hermex.status"') IS NOT 'resolved'))
                AND o.state IN ('pending','accepted') AND o.expires_at>? AND s.expires_at>?
                AND EXISTS (SELECT 1 FROM json_each(s.categories) WHERE value='attention') LIMIT 1""",
                (job["principal"], job["installation_id"], job["scope"], job["environment"],
                 job["event_id"], req_collapse_id, now, now)).fetchone()
        else:
            covered = db.execute("""SELECT 1 FROM outbox o JOIN subscriptions s ON s.id=o.subscription_id
                WHERE s.principal=? AND s.installation_id=? AND s.scope=? AND s.kind='alert' AND s.environment=?
                AND o.event_id=? AND o.state IN ('pending','accepted') AND o.expires_at>? AND s.expires_at>?
                AND EXISTS (SELECT 1 FROM json_each(s.categories) WHERE value='attention') LIMIT 1""",
                (job["principal"], job["installation_id"], job["scope"], job["environment"],
                 job["event_id"], now, now)).fetchone()
        # Reserve in the same durable ledger as Done, before any APNs send.
        if covered is None and _reserve_alert(db, job, f"attention:{job['event_id']}", now):
            aps["alert"] = generic_alert(aps["content-state"]["status"])

    def _enqueue_terminal_activity(self, db, sub, run, scope, preview=None, *, announce=True):
        now = self.clock()
        self._register_activity_cleanup(db, sub, now)
        cleanup = db.execute("SELECT * FROM activity_cleanup WHERE subscription_id=?", (sub["id"],)).fetchone()
        if cleanup["cleanup_until"] <= now:
            return
        if cleanup["finished_at"]:
            # A recovered/rotated token still gets terminal replay, never another Done alert.
            db.execute("UPDATE activity_cleanup SET completed=0 WHERE subscription_id=?", (sub["id"],))
            if cleanup["completed"] or self._end_ready(cleanup, now):
                self._queue_activity_end(db, sub, cleanup["cleanup_until"], json.loads(cleanup["payload"]), now)
            return
        preview = preview or AlertPreview.from_json(run.get("presentation"))
        has_completion_alerts = self._device_has_completion_alerts(db, sub, now)
        done = (announce and run["status"] == "complete" and not run.get("activity_expired")
                and run["updated_at"] + 120 > now and sub["expires_at"] > now)
        # When alerts are enabled the card shows Done for ~4s then ends; when alerts are off,
        # the Done card stays on Lock Screen for 15 minutes so it remains the completion surface.
        dismissal_after = (
            (_DONE_CARD_BEAT_S if has_completion_alerts else _DONE_CARD_NO_ALERTS_DISMISS_S)
            if done else 120
        )
        # Cleanup retains public words/counts only, not the reply/chat held for the Island beat.
        end = activity_payload(run, scope, now, preview=preview, dismissal_after=dismissal_after)
        db.execute("""UPDATE activity_cleanup SET finished_at=?, payload=?, end_due=?, announced_at=?
            WHERE subscription_id=?""", (run["updated_at"], json.dumps(end),
                                        now + _DONE_CARD_BEAT_S if done else now,
                                        0 if done else -1, sub["id"]))
        db.execute("DELETE FROM outbox WHERE subscription_id=? AND state='pending'", (sub["id"],))
        if done:
            update = activity_payload(run, scope, now, preview=preview, previews=self._device_previews(db, sub))
            aps = update["aps"]
            aps.pop("dismissal-date")
            aps.update(event="update", **{"stale-date": int(now + 120), "relevance-score": 100})
            _insert_job(db, sub, run["run_id"], f"{sub['id']}:{run['run_id']}:done:{sub['version']}", update,
                        run["updated_at"] + 120, now)
        else:
            self._queue_activity_end(db, sub, cleanup["cleanup_until"], end, now)

    @staticmethod
    def _queue_activity_end(db, sub, expires, payload, now):
        # Give genuine retries/re-queues a unique event_id so outbox_device_event never drops them.
        prefix = f"{sub['id']}:{sub['run_id']}:end:{sub['version']}"
        existing_pending = db.execute(
            "SELECT 1 FROM outbox WHERE subscription_id=? AND event_id LIKE ? AND state='pending' AND expires_at>?",
            (sub["id"], prefix + "%", now),
        ).fetchone()
        if existing_pending is not None:
            return
        db.execute("DELETE FROM outbox WHERE subscription_id=? AND event_id LIKE ? AND (state='failed' OR expires_at<=?)",
                   (sub["id"], prefix + "%", now))
        event_id = f"{prefix}:{uuid.uuid4().hex[:8]}"
        _insert_job(db, sub, sub["run_id"], event_id, payload, expires, now)

    def _claim_activity_finish(self, db, job, now):
        aps = job["payload"]["aps"]
        if aps["event"] == "end":
            self._restore_final_preview(db, job, now)
            return
        if not aps["content-state"]["isFinal"]:
            return
        # Reply owns the sound: never attach a generic "Ava · Done" alert or reserve done-alert here.
        aps.pop("alert", None)
        db.execute("""UPDATE activity_cleanup SET announced_at=?, end_due=?
            WHERE subscription_id=? AND announced_at=0""", (now, now + _DONE_CARD_BEAT_S, job["subscription_id"]))

    def _restore_final_preview(self, db, job, now):
        from .mobile_push_store import _RUNS
        aps = job["payload"]["aps"]
        if now >= aps["dismissal-date"] or not self._device_previews(db, job):
            return
        run = db.execute(f"{_RUNS} WHERE run_id=?", (job["run_id"],)).fetchone()
        if run is None:
            return
        content = aps["content-state"]
        projected = {**dict(run), "status": content["status"],
                     "started_at": content["startedAt"] + SWIFT_EPOCH,
                     "updated_at": content["updatedAt"] + SWIFT_EPOCH,
                     "activity_expired": content.get("activityExpired", False)}
        scope = Scope(run["surface"], run["profile"], run["session_id"])
        aps["content-state"] = content_state(projected, scope,
            preview=AlertPreview.from_json(run["presentation"]), previews=True)

    def _maintain_activity_cleanup(self, db, now, running):
        from .mobile_push_store import _RUNS
        # Import existing registered activities once on upgrade. Keep the predecessor's tables intact.
        db.execute("""INSERT OR IGNORE INTO activity_cleanup (subscription_id, cleanup_until)
            SELECT id, ? FROM subscriptions WHERE kind='activity'""", (now + 12 * 3600,))
        rows = db.execute("""SELECT s.*, c.finished_at, c.payload AS end_payload, c.cleanup_until,
            c.end_due, c.announced_at, c.completed FROM subscriptions s
            JOIN activity_cleanup c ON c.subscription_id=s.id WHERE c.cleanup_until>?""", (now,)).fetchall()
        for sub in rows:
            if not sub["finished_at"]:
                run = db.execute(f"{_RUNS} WHERE run_id=?", (sub["run_id"],)).fetchone()
                if run is None:
                    continue
                self._register_activity_cleanup(db, sub, now)
                if run["status"] in TERMINAL or sub["expires_at"] <= now + 120:
                    projected = dict(run)
                    if run["status"] not in TERMINAL:
                        projected.update(status="cancelled", updated_at=min(now, sub["expires_at"]), activity_expired=True)
                    self._enqueue_terminal_activity(db, sub, projected,
                        Scope(sub["surface"], sub["profile"], sub["session_id"]), announce=False)
                elif run["run_id"] in running:
                    self._heartbeat_activity(db, sub, dict(run), now)
            elif not sub["completed"] and self._end_ready(sub, now):
                db.execute("DELETE FROM outbox WHERE subscription_id=? AND state='pending' AND json_extract(payload, '$.aps.event')='update'",
                           (sub["id"],))
                self._queue_activity_end(db, sub, sub["cleanup_until"], json.loads(sub["end_payload"]), now)
        db.execute("DELETE FROM subscriptions WHERE id IN (SELECT subscription_id FROM activity_cleanup WHERE cleanup_until<=?)", (now,))
        self._activity_cleanup_active = any(
            not sub["finished_at"] or (not sub["completed"] and not self._end_ready(sub, now))
            for sub in rows
        )

    @staticmethod
    def _end_ready(sub, now):
        # Never let a delayed worker show an old Done alert; the final card's deadline is fixed.
        return sub["finished_at"] + 120 <= now or sub["announced_at"] != 0 and sub["end_due"] <= now

    def _heartbeat_activity(self, db, sub, run, now):
        waiting = run["status"] in ATTENTION
        working = run["status"] in {"starting", "thinking", "responding", "usingTool"}
        if (not (working or waiting)
                or run["owner"] != self.owner or sub["expires_at"] <= now + 120
                or now - run["started_at"] > 4 * 3600):
            return
        preview = AlertPreview.from_json(run.get("presentation"))
        if waiting:
            from .mobile_push_attention import deadline
            req_deadline = deadline(preview)
            # Never heartbeat an expired attention request; keep unexpired ones fresh until their real deadline.
            if req_deadline is not None and now >= req_deadline:
                return
            if now - run["updated_at"] < 100 or now - sub["last_timestamp"] < 100:
                return
            if db.execute("SELECT 1 FROM outbox WHERE subscription_id=? AND state='pending' AND expires_at>?",
                          (sub["id"], now)).fetchone():
                return
            scope = Scope(sub["surface"], sub["profile"], sub["session_id"])
            projected = {**run, "updated_at": now}
            payload = activity_payload(projected, scope, now, preview=preview, previews=self._device_previews(db, sub))
            expires = min(sub["expires_at"], req_deadline) if req_deadline is not None else min(sub["expires_at"], now + 120)
            if expires <= now:
                return
            _insert_job(db, sub, run["run_id"], f"{sub['id']}:heartbeat:{int(now)}", payload,
                        expires, now, urgent=False)
            return
        started = preview.step_started_at if preview and preview.step_started_at else run["updated_at"]
        if now - started <= 120 or now - sub["last_timestamp"] < 100:
            return
        if db.execute("SELECT 1 FROM outbox WHERE subscription_id=? AND state='pending' AND expires_at>?",
                      (sub["id"], now)).fetchone():
            return
        scope = Scope(sub["surface"], sub["profile"], sub["session_id"])
        payload = activity_payload(run, scope, now, preview=preview, previews=self._device_previews(db, sub))
        _insert_job(db, sub, run["run_id"], f"{sub['id']}:heartbeat:{int(now)}", payload,
                    min(sub["expires_at"], now + 120), now, urgent=False)
