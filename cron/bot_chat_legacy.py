"""``cron/bot_chat_pending``: Bot Chat outputs whose target owner was not running yet.

``defer`` parks one (a target whose gateway is down or still starting, or that refused the send
for its own state: ``bots.failure_reasons.OWNER_STATE_REFUSALS``), and
the retired CLI lane left records of the same shape behind. Each still-``queued`` record is handed,
under its own id, to the target profile's live owner through the canonical
``bots.live_delivery.deliver_to_live_owner`` door (idempotent per id). Records are
never deleted: they keep their final status as evidence, exactly as the old drain did.
A ``claimed`` record is an uncertain turn and is never resent. Exact-session wakes
retain their session id and are admitted/observed through the native authority, never Bot Chat.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from hermes_dir_acl import make_user_dir

from hermes_constants import get_hermes_home
from utils import atomic_json_write

logger = logging.getLogger(__name__)
_warned: set[Path] = set()


def _pending_path(key: str) -> Path:
    import re
    if not isinstance(key, str) or re.fullmatch(r"[0-9a-f]{32,64}", key) is None:
        raise ValueError("invalid pending delivery id")
    return get_hermes_home().resolve() / "cron" / "bot_chat_pending" / f"{key}.json"


def read_pending(key: str) -> dict | None:
    try:
        record = json.loads(_pending_path(key).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    if not isinstance(record, dict):
        raise ValueError("pending delivery is not a JSON object")
    return record


def defer(key: str, job: dict, content: str, home: Path, *, for_failure: bool,
          session_id: str | None = None, suppressed: bool = False) -> dict:
    """Park never-admitted output; retries retain the payload, target and final disposition."""
    import time
    from hermes_cli.active_sessions import _FileLock

    path = _pending_path(key)
    make_user_dir(path.parent, parents=True, exist_ok=True, mode=0o700)
    with _FileLock(path.with_suffix(".lock")):
        record: dict | None = read_pending(key)
        if record is not None:
            if (record.get("content") != content or record.get("home") != str(home)
                    or bool(record.get("for_failure")) != for_failure
                    or record.get("session_id") != session_id):
                raise ValueError("delivery id already belongs to a different payload")
            if suppressed and record.get("status") == "queued":
                record.update(status="suppressed", error=None)
                atomic_json_write(path, record, fsync_dir=True, mode=0o600)
            return record
        record = dict(
            id=key, status="suppressed" if suppressed else "queued",
            job={k: job[k] for k in ("id", "name", "execution_id", "_session_run_id") if k in job},
            content=content, home=str(home), for_failure=for_failure, sequence=time.time_ns())
        if session_id is not None:
            from cron.session_delivery import _wake_subject
            record['wake_subject'] = _wake_subject(home, session_id)
            record["session_id"] = session_id
        atomic_json_write(path, record, fsync_dir=True, mode=0o600)
        return record


def _queued(root: Path) -> list[tuple[Path, dict]]:
    found = []
    for path in root.glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(record, dict):
                raise ValueError(f"expected a JSON object, got {type(record).__name__}")
        except (OSError, ValueError) as exc:
            if path not in _warned:
                _warned.add(path)
                logger.error("Unreadable legacy Bot Chat pending record %s kept as evidence: %s", path, exc)
            continue
        if record.get("status") in {"queued", "transferred"} or (
                record.get("status") in {"settled", "failed"}
                and not record.get("bookkeeping_settled") and not record.get("bookkeeping_closed")):
            found.append((path, record))
    return sorted(found, key=lambda item: (item[1].get("sequence", 0), item[0].name))


def parked_execution(execution_id: str) -> bool:
    """True while a run's Bot Chat output still waits here: its delivery reached nobody yet, so the
    run must not settle as delivered (``cron.delivery_outcome``)."""
    root = get_hermes_home().resolve() / "cron" / "bot_chat_pending"
    # ``_queued`` also yields transferred and unsettled terminal records; only ``queued`` reached nobody.
    return root.is_dir() and any(
        record.get("status") == "queued" and (record.get("job") or {}).get("execution_id") == execution_id
        for _, record in _queued(root))


def deferrable_failure(exc: Exception) -> str | None:
    """Why a failed ``bot_relay.deliver`` admitted nothing a same-id resend cannot finish, or None.

    An owner-state refusal (``OWNER_STATE_REFUSALS``: a drain for restart or update, a full FIFO,
    compression busy, a live CLI holding the chat, ...) leaves the id resendable on the authority,
    and a ``PreDialError`` never reached it. The door is idempotent per id, so the defer lane's
    later resend admits at most once (#141890). A failure after the dial and every other refusal
    keep the unverified outcome."""
    from hermes_cli.gateway_client import GatewayRPCError
    from bots.failure_reasons import OWNER_STATE_REFUSALS
    from bots.live_delivery import PreDialError
    if isinstance(exc, PreDialError):
        return "target authority unreachable before the send"
    if isinstance(exc, GatewayRPCError) and str(exc) in OWNER_STATE_REFUSALS:
        return f"target owner busy ({exc})"
    return None


def park(job: dict, key: str, content: str, home: Path, target: str, *, for_failure: bool, why: str) -> str:
    """Park a never-admitted output under its delivery id; a later tick admits it (``drain_legacy_pending``)."""
    defer(key, job, content, home, for_failure=for_failure)
    job.setdefault("_bot_chat_delivery_receipts", {})[target] = {"status": "queued", "delivery_id": key}
    return f"{target} queued (receipt {key}): {why}; admitted once it clears"


def _malformed(record: dict) -> str:
    """Why *record* can never be handed off (empty when its required fields are usable)."""
    missing = [key for key in ("id", "home", "content")
               if not isinstance(record.get(key), str) or not record.get(key)]
    if missing:
        return f"malformed legacy bot-chat record (missing {', '.join(missing)}); not delivered"
    if not isinstance(record.get("job") or {}, dict):
        return "malformed legacy bot-chat record (job is not an object); not delivered"
    if "session_id" in record and (not isinstance(record["session_id"], str) or not record["session_id"]):
        return "malformed scheduled wake (session_id is empty or not a string); not delivered"
    return ""


def _dispose(path: Path, record: dict) -> bool:
    """Decide one queued record in place; False leaves it queued for a later tick."""
    from cron.scheduler_delivery import BOT_CHAT_POLICY_PLATFORM, bot_chat_message, bot_chat_notification_category
    from gateway.warning_notifications import warning_notifications_enabled
    from hermes_cli.config_effective import load_user_config_effective
    from bots.live_delivery import deliver_to_live_owner, find_canonical_live_owner

    if reason := _malformed(record):
        record.update(status="ambiguous", error=reason)
        return True
    if "session_id" in record:
        from cron.session_delivery import transfer_pending
        return transfer_pending(path, record)
    home = Path(record["home"]).resolve()
    for_failure = bool(record.get("for_failure"))
    if not (home / "state.db").is_file():
        record.update(status="ambiguous", error=f"bot-chat delivery target no longer exists: {home}")
    elif for_failure and not warning_notifications_enabled(
            BOT_CHAT_POLICY_PLATFORM, load_user_config_effective(home / "config.yaml")):
        record.update(status="suppressed", error=None)
    else:
        try:
            owner = find_canonical_live_owner(home)
        except ValueError:
            return False  # Owner not ready: discovery uncertainty is not a disposition.
        if owner is None:
            return False
        try:
            receipt = deliver_to_live_owner(
                home, owner, bot_chat_message(record.get("job") or {}, record["content"]),
                delivery_id=record["id"],
                # The parked raw output decides it exactly as the live lane did (same id, same category).
                notification_category=bot_chat_notification_category(record["content"], for_failure=for_failure))
        except Exception as exc:
            # The door is idempotent per id (a replay returns the existing receipt), so the
            # record stays queued for the next tick; log loudly once, quietly after.
            logger.log(logging.DEBUG if path in _warned else logging.WARNING,
                       "Legacy Bot Chat pending record %s not handed off yet: %s", path, exc, exc_info=True)
            _warned.add(path)
            return False
        receipt_status = receipt.get("status") if isinstance(receipt, dict) else None
        record.update(status="transferred", error=None, receipt_status=receipt_status)
    return True


def _close_terminal_wake(path: Path, record: dict, *, changed: bool = False) -> None:
    """Repair old terminal receipts too, without ever submitting their payload again."""
    from cron.session_delivery import transfer_pending
    from cron.session_delivery_outcome import bookkeeping_closed_reason, settle_pending

    if (record.get("status") not in {"settled", "failed"}
            or record.get("bookkeeping_settled") or record.get("bookkeeping_closed")):
        if changed:
            atomic_json_write(path, record, fsync_dir=True, mode=0o600)
        return
    before = dict(record)
    try:
        reason = bookkeeping_closed_reason(path, record)
    except Exception:
        if changed:
            atomic_json_write(path, record, fsync_dir=True, mode=0o600)
        raise
    verified = True
    if reason:
        record["bookkeeping_closed"] = reason
    elif not (record.get("session_id") and record.get("admission_id")):
        from cron.bot_chat_outcome import observe_pending
        verified = observe_pending(record)
    elif "admission_outcome" not in record:
        verified = transfer_pending(path, record)
    if before["status"] == "failed" and record.get("status") == "settled":
        record.clear()
        record.update(before)
        verified = False
    # Persist observation before write-back. A failed jobs save must remain retryable.
    if changed or record != before:
        atomic_json_write(path, record, fsync_dir=True, mode=0o600)
    if not reason and verified and settle_pending(path, record):
        record["bookkeeping_settled"] = True
        atomic_json_write(path, record, fsync_dir=True, mode=0o600)


def _drain_one(path: Path) -> dict | None:
    from hermes_cli.active_sessions import _FileLock

    with _FileLock(path.with_suffix(".lock")):
        record = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(record, dict):
            raise ValueError("pending delivery is not a JSON object")
        if record.get("status") not in {"queued", "transferred"}:
            _close_terminal_wake(path, record)
            return record  # A legacy claim or unknown turn is never replayed.
        if record.get("status") == "transferred" and not (
                record.get("session_id") and record.get("admission_id")):
            from cron.bot_chat_outcome import observe_pending
            if observe_pending(record):
                _close_terminal_wake(path, record, changed=True)
            return record
        if _dispose(path, record):
            _close_terminal_wake(path, record, changed=True)
        return record


def drain_pending(key: str) -> dict | None:
    """Process one exact receipt, serializing producers, drainers and direct callers."""
    from cron.jobs import drain_jobs_read_scope

    with drain_jobs_read_scope():
        return _drain_one(_pending_path(key))


def drain_legacy_pending() -> None:
    """Hand queued records to their owner and observe admitted wakes; never replay uncertain turns."""
    from cron.bot_chat_outcome import settle_bot_chat_jobs
    from cron.jobs import drain_jobs_read_scope

    with drain_jobs_read_scope():
        settle_bot_chat_jobs()
        root = get_hermes_home().resolve() / "cron" / "bot_chat_pending"
        if not root.is_dir():
            return
        for path, _ in _queued(root):
            try:
                record = _drain_one(path)
            except Exception as exc:
                logger.log(logging.DEBUG if path in _warned else logging.WARNING,
                           "Legacy Bot Chat pending record %s left queued: %s", path, exc, exc_info=True)
                _warned.add(path)
                continue
            if record is not None:
                logger.info("Legacy Bot Chat pending record %s -> %s", path.name, record["status"])
                job = record.get("job") or {}
                if record["status"] in ("transferred", "suppressed") and job.get("execution_id"):
                    # The run was held at ``delivery_queued`` while parked; the hand-off is its outcome.
                    from cron.delivery_outcome import settle_quietly
                    settle_quietly(job.get("id"), job["execution_id"])
