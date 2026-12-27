"""Read models for mobile inboxes and exact transcript views on one profile's store."""

from __future__ import annotations

from threading import Event
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, ContextManager, Mapping, Protocol, Sequence


# Match SessionSourcePolicy.inboxEligible, including legacy spellings. The notification
# policy is narrower (it omits gui) and cannot be used to decide what to list.
_WIDGET_SOURCES = frozenset({"cli", "codex", "desktop", "gateway", "gui", "local", "tui", "webui", "mobile"})


def widget_source_eligible(source: object) -> bool:
    return isinstance(source, str) and source.strip().lower() in _WIDGET_SOURCES


class MobileActivity(Protocol):
    """Bounded activity reads over a caller's already-open, read-only connection."""

    def lineages(self, ids: Sequence[str]) -> dict[str, list[str]]:
        """Upstream and downstream continuations for each root, excluding forks."""
        ...

    def last_chat_activity(self, excluded_sources: Sequence[str]) -> Any:
        """Latest human-chat timestamp, including stores predating hidden sessions."""
        ...

    def session_summary(self, session_id: str | None) -> dict[str, Any] | None: ...
    def in_bot_lineage(self, session_id: str) -> bool: ...


class HistoryInterrupted(TimeoutError):
    """A cancelled or over-budget read. A candidate seek may resume at the same position."""


class HistorySnapshot(Protocol):
    """A consistent read view. Rows, search cursors and revisions belong to this view only."""

    def owned_lineage(self, session_id: str, profile: str) -> list[str]:
        """Reject hidden internal sessions and foreign or unselected paths."""
        ...

    def generation_data(self, chain: Sequence[str]) -> list[Any]:
        """Revision inputs covering row high-water marks, rewinds and session endings."""
        ...

    def lineage_rows(self, chain: Sequence[str]) -> list[dict[str, int]]:
        """Representative row ids in display order, with their stable logical ids."""
        ...

    def messages(self, ids: Sequence[int]) -> list[dict[str, Any]]:
        """Decode just the requested representatives, in request order."""
        ...

    def metadata_ids(self, query: str, offset: int, limit: int) -> list[str]: ...
    def high_water(self) -> int: ...
    def replaced(self) -> bool: ...
    def cancel_when(self, check: Callable[[], bool] | None) -> None: ...
    def search_text(self, content: Any) -> str: ...
    def search_prefix(self, query: str) -> str: ...

    def candidates(
        self, prefix: str, chain: Sequence[str] | None, after: int, high_water: int,
        *, deadline: float, cancelled: Event, batch: int,
    ) -> tuple[list[dict[str, Any]], int, bool]:
        """Page of candidate matches, last id examined, and whether the scan ended."""
        ...


@dataclass(frozen=True, slots=True)
class MobileHistoryRow:
    """One display generation, retaining its first logical id and full tool result."""
    row_id: int
    logical_id: int
    role: str
    display_kind: str | None
    history: list[dict[str, Any]]
    timestamp: float | None
    tool_call_id: str | None
    tool_content: Any


class HistoryPageCache(Protocol):
    """A cache never retains the connection. A read in a transaction must bypass the cache."""

    def lookup(self, path: Path, identity: tuple[int, int] | None, key: tuple) -> tuple[Any, Any]:
        ...

    def publish(self, token: Any, key: tuple, rows: Sequence[Sequence[Any]]) -> None:
        ...


@dataclass(frozen=True, slots=True)
class ListJournal:
    """Session projection bounds and the classification of surviving changed rows."""
    identity: tuple[int, int]
    low: int
    high: int
    # None means the journal no longer covers the cursor or a deleted id lost its lineage.
    changes: Mapping[str, tuple[str, bool, bool]] | None


class MobileReads(Protocol):
    """A borrowed view whose lifetime is bounded by the caller's persistence handle."""

    def history_snapshot(self) -> ContextManager[HistorySnapshot]:
        """Read selected lineages, search and message windows from one generation."""
        ...

    def canonical_chat(self, title: str) -> tuple[dict, dict, list[str]]:
        """Read the sole exact title match, its tip and compression chain in one snapshot.
        Raise ValueError on an absent, ambiguous or non-root match."""
        ...

    def history_page(self, tip_id: str, chain: Sequence[str], *, before: int, limit: int,
                     cache: HistoryPageCache) -> tuple[list[MobileHistoryRow], bool]:
        """Read a full-fidelity display page in logical order and whether another page exists."""
        ...

    def reply_heads(self, ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """The last visible assistant reply per segment, with at most 1200 characters of content."""
        ...

    def destination_chains(self, stored_ids: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
        """Selected root-to-tip metadata for each requested id. Omit incomplete paths."""
        ...

    def thread_parents(self, lineages: Mapping[str, Sequence[str]]) -> Mapping[str, str]:
        """Resolve thread origins for precomputed paths in a single batch."""
        ...

    def widget_signature(self) -> tuple[tuple[Any, ...], ...]:
        """Inbox metadata and final reply coordinates, ordered by stored id."""
        ...

    def list_journal(self, after: int | None) -> ListJournal | None:
        """Read within widget_snapshot. None if the producer contract is unavailable."""
        ...

    def widget_snapshot(self, *, track_signature: bool = False) -> ContextManager[None]:
        """Pin one listing cut. Enable signature reuse only when this view will read it."""
        ...
