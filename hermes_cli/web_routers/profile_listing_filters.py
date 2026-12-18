"""Server-side History search and clean-up row filters for profile session listings."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Optional

from persistence import AuthorityRefusal, SessionId
from persistence.conversation.sessions import SessionQuery, SessionWindow


def _fold_case(text: str) -> str:
    """Case-fold that matches whatever a client locale lowers to: Turkish dotted/dotless I fold to ``i``, so
    the server's matches are a superset of the client's own locale-aware filter, which still runs."""
    return text.casefold().replace("\u0307", "").replace("\u0131", "i")


class _PinnedReach:
    """Whether a listed row's delete would remove a pinned record, by the writer's own target walk
    (``delete_footprint``: every segment of the conversation, a sibling continuation, a delegate subtree),
    so no unlisted record escapes the check. A walk the store refuses counts as pinned: a clean-up must not
    offer what it cannot vouch for.

    The walk scans the store, so it runs only for rows that share a family with a pinned record. Every edge
    the walk follows (a continuation, a reset segment, a delegate child) is a parent link or a
    ``_delegate_from`` marker, so one read of those links per profile tells which rows can reach a pin."""

    def __init__(self, store, owner) -> None:
        self._store, self._owner = store, owner
        self._hot: Optional[set[str]] = None

    def _families_with_a_pin(self) -> set[str]:
        entries = self._store.sessions.list_sessions(
            SessionQuery(include_children=True, include_subagents=True, include_archived=True, include_hidden=True,
                         include_pinned=True, project_compression_tips=False),
            SessionWindow(limit=None), compact_rows=True, include_preview=False)
        link: dict[str, str] = {}  # union-find over parent links and delegate markers

        def root(sid: str) -> str:
            while (up := link.get(sid, sid)) != sid:
                link[sid] = link.get(up, up)
                sid = up
            return sid

        def join(child: str, parent: Optional[str]) -> None:
            if parent:
                link[root(child)] = root(parent)

        pinned = []
        for entry in entries:
            record = entry.session
            join(record.session_id, record.parent_session_id)
            if record.pinned:
                pinned.append(record.session_id)
        for sid in self._store.sessions.session_ids_with_model_config_key("_delegate_from") if pinned else ():
            record = self._store.sessions.get(sid)
            marker = None if record is None else record.model_config.get("_delegate_from")
            join(sid, marker if isinstance(marker, str) else None)
        hot = {root(sid) for sid in pinned}
        return {entry.session.session_id for entry in entries if root(entry.session.session_id) in hot}

    def __call__(self, row: dict[str, Any]) -> bool:
        if row.get("pinned"):
            return True
        if self._hot is None:
            self._hot = self._families_with_a_pin()
        if row["id"] not in self._hot:
            return False
        try:
            targets = self._store.runtime.delete_footprint(SessionId(row["id"]), owner=self._owner).targets
        except AuthorityRefusal:
            return True
        return any((record := self._store.sessions.get(SessionId(sid))) is not None and record.pinned for sid in targets)


@dataclass(frozen=True)
class _ListRowFilter:
    """Row predicates a client would otherwise apply over EVERY page (#165272): Desktop's History
    search (``search`` in a row's title, first-message preview or id, case-insensitive) and its
    clean-up dry run (``active_before``: last activity before that epoch; ``max_messages``;
    ``exclude_pinned``: no chat whose delete would remove a pinned record, by the delete's own target walk).
    While one is set the profile is read once and matched here, ``total`` counts the matches, and the
    archived view is a predicate (a pinned back-fill row outside it is not a match)."""

    archived: str
    settled: str = "include"
    search: str = ""
    active_before: Optional[float] = None
    max_messages: Optional[int] = None
    exclude_pinned: bool = False
    #: The owner rule the delete walk reads stored owners by (the canonical delete's own ``owner_rule()``).
    owner: Any = None

    @property
    def active(self) -> bool:
        return (bool(self.search) or self.active_before is not None or self.max_messages is not None
                or self.exclude_pinned)

    def matches(self, row: dict[str, Any], pinned: Optional[Callable[[dict[str, Any]], bool]]) -> bool:
        """``pinned``: the profile's :class:`_PinnedReach` while ``exclude_pinned`` is set."""
        if self.archived != "include" and bool(row.get("archived")) != (self.archived == "only"):
            return False
        if self.settled != "include" and bool(row.get("settled")) != (self.settled == "only"):
            return False
        haystack = _fold_case(f"{row.get('title') or ''}\n{row.get('preview') or ''}\n{row.get('id') or ''}")
        last_active = row.get("last_active") or row.get("started_at") or 0
        return ((not self.search or self.search in haystack)
                and (self.active_before is None or 0 < last_active < self.active_before)
                and (self.max_messages is None or (row.get("message_count") or 0) <= self.max_messages)
                and not (pinned is not None and pinned(row)))
