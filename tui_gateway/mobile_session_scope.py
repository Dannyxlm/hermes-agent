"""Stored ordinary-session destinations; canonical Bot Chat authority stays separate."""
from pathlib import Path

from persistence.conversation.sessions import CANONICAL_BOT_CHAT_TITLE
from persistence_assembly import mobile_reads, open_persistence_reader
from .mobile_push_payloads import Scope


def projection_destinations(db, profile, stored_ids):
    """Resolve a page using the same selected continuation step as SessionDB.

    Only metadata is read; branch/reset/delegate children never join the path.
    The input title is kept separately from the root read marker and tip title.
    Missing or depth-capped lineages are omitted, never partially projected;
    one invalid destination must not discard evidence for the rest of the page.
    """
    grouped = mobile_reads(db).destination_chains(stored_ids)
    result = {}
    for key, chain in grouped.items():
        root, tip = chain[0], chain[-1]
        canonical = root['title'] == CANONICAL_BOT_CHAT_TITLE
        # Canonical Bot Chats have their own producer surface, not native_session.
        try:
            scope = Scope('native' if canonical else 'native_session', profile, root['id'])
        except ValueError:
            # Legacy/malformed stored IDs cannot be used as push destinations.
            continue
        result[key] = {'scope': scope, 'tip': tip['id'], 'title': root['input_title'],
                       'root': {'id': root['id'], 'last_read_at': root['last_read_at'],
                                '_lineage_ids': [row['id'] for row in chain]}}
    return result


def live_draft(home, stored_id):
    """Only an authenticated attached transport in the same host-owner/profile scope may read a draft.

    The owner subject identifies the host, not an individual login; transport membership is the live gate.
    """
    from . import server
    from .transport import current_transport
    from gateway.session_identity import is_authenticated_identity
    peer = current_transport()
    if not is_authenticated_identity(getattr(peer, 'auth_identity', None)):
        return None
    owner = server._transport_auth_user_id(peer)
    with server._sessions_lock:
        for session in server._sessions.values():
            if (session.get('session_key') != stored_id or session.get('_finalized')
                    or Path(session.get('profile_home') or server._hermes_home).resolve() != Path(home).resolve()
                    or not owner or session.get('auth_user_id') != owner
                    or not server._session_transport_contains(session, peer)
                    or session.get('history') or session.get('parent_session_id')
                    or session.get('pending_title') == CANONICAL_BOT_CHAT_TITLE):
                continue
            return {'id': stored_id, 'source': session.get('source'), 'user_id': owner,
                    'title': session.get('pending_title'), 'started_at': session['created_at'],
                    'cwd': session.get('cwd'), 'model': (session.get('model_override') or {}).get('model')}
    return None


def resolve_destination(profile, home, stored_id, *, allow_canonical=False):
    """Exact ID only, profile DB only, compression continuations only (never branches).

    When ``allow_canonical=True`` (Live Activity registration/refresh for Ava's Home chat),
    a verified unarchived canonical Bot Chat resolves to ``Scope("native", profile, root_id)``.
    """
    path = Path(home) / "state.db"
    if not path.is_file():
        raise FileNotFoundError("profile state unavailable")
    with open_persistence_reader(path) as db:
        row = db.sessions.get(stored_id)
        if not row:
            draft = live_draft(home, stored_id)
            if draft is not None:
                return Scope("native_session", profile, stored_id), stored_id, draft.get('title') or "Hermex Ava"
            raise ValueError("unknown stored session")
        chain = db.lineage.lineage(stored_id)
        if not chain:
            raise ValueError("unknown lineage")
        root, tip = db.sessions.get(chain[0]), db.sessions.get(chain[-1])
        if not root or not tip:
            raise ValueError("unknown lineage")
        is_canonical = any(r.title == CANONICAL_BOT_CHAT_TITLE for r in (root, tip))
        if is_canonical:
            if not allow_canonical:
                raise ValueError("Bot Chat requires canonical registration")
            if root.title != CANONICAL_BOT_CHAT_TITLE or root.archived or tip.archived:
                raise ValueError("canonical unavailable")
            if db.sessions.title_holder(CANONICAL_BOT_CHAT_TITLE, excluding=root.session_id) is not None:
                raise ValueError("canonical unavailable")
            return Scope("native", profile, root.session_id), tip.session_id, tip.title or "Hermex Ava"
        return Scope("native_session", profile, root.session_id), tip.session_id, tip.title or "Hermex Ava"


# Desktop's Chats split (apps/desktop: SIDEBAR_EXCLUDED_SOURCES + MESSAGING_SESSION_SOURCE_IDS in
# lib/session-source.ts). Copied, not invented: a chat alerts under "All chats" only if it is listed.
UNLISTED_SOURCES = frozenset({
    "acp", "cron", "kanban", "oneshot", "subagent", "delegate", "tool",
    "telegram", "discord", "slack", "mattermost", "matrix", "signal", "whatsapp", "bluebubbles",
    "photon", "homeassistant", "email", "sms", "webhook", "api_server", "weixin", "wecom", "qqbot",
    "yuanbao", "dingtalk", "feishu",
})


def listed_chat(home, root_id):
    """True when a lineage root is a human chat the user's Chats list shows (R2).

    Messaging platforms, cron, Kanban workers, tool sessions and delegate children never are;
    a delegate child is recognised by its source or by the ``_delegate_from`` creation marker,
    because children spawned under a Desktop turn inherit ``desktop`` as their source.
    """
    path = Path(home) / "state.db"
    if not path.is_file():
        return False
    with open_persistence_reader(path) as db:
        row = db.sessions.get(root_id)
    if not row:
        return False
    if str(row.source or "").strip().lower() in UNLISTED_SOURCES:
        return False
    return not row.model_config_corrupt and not row.model_config.get("_delegate_from")
