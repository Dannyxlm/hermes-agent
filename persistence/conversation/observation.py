"""Incremental observation and lineage reads on one borrowed session database snapshot."""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Protocol


@dataclass
class Observation:
    schema: int
    through: int | None
    fields: tuple
    fingerprints: dict
    digest: int

    @property
    def signature(self):
        # Commutative: adding/removing just one row never rehashes all history.
        return self.fields, self.digest, len(self.fingerprints)


class SessionFileReads(Protocol):
    """The caller retains the connection and cache. No method opens a separate connection."""

    def projection_snapshot(self, previous: Observation | None) -> AbstractContextManager[
        tuple[Observation | None, dict, set | None, set]
    ]:
        """Read the watermark and changes in the transaction used to classify delegates."""
        ...

    def delegate_session_ids(self, ids: list, available: set) -> set: ...

    def thread_lineage(self, session_id: str) -> frozenset: ...

    def thread_tip(self, session_id: str) -> str: ...

    def committed_result(self, admission_id: str) -> dict: ...

    def settled_at(self, admission_id: str) -> float | None:
        """When this turn's result was committed; None for a turn that has none yet, or from before it was recorded."""
        ...
