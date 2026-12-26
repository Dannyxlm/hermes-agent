"""Consent for one gated write: what the human is shown, and proof that it is what runs.

A write or patch that trips an approval gate is planned first, without side effects, by running the
very code that will apply it against :class:`_DryRun`. The plan gives both halves of consent:

* the evidence on the card (diff, counts, paths), rendered from the planned before/after text, and
* the binding: the backend, how every path resolved, the identity and exact bytes of every entry the
  call touches, and each mutation in order.

After the answer the caller takes its locks, asks :meth:`WriteConsent.drift`, and runs the call on
:meth:`WriteConsent.guard`, which checks the entry again right before each mutation. Nothing here ever
reads the controller's disk for a remote backend: every question goes through the call's own
``file_ops``. An entry that cannot be identified there cannot be approved.

Built only when a gate really asks: a pre-approved write costs nothing here.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Mapping

from agent.file_safety import get_read_block_error, get_write_denied_error
from tools.approval_diff import MAX_PATHS, FileChange, attach_evidence, display_path, render_changes
from tools.builtin.files.operations import PreparedWrite, ReplacePlan
from tools.builtin.files.models import (
    EntrySnapshot, PatchResult, ReadResult, WriteResult, _detect_line_ending, _has_bom, _strip_bom)
from tools.builtin.files.v4a import (
    OperationType, PatchOperation, _overlay_key, apply_v4a_operations, parse_v4a_patch)

MAX_PREVIEW_FILE_BYTES = 512 * 1024
MAX_PREVIEW_CALL_BYTES = 2 * 1024 * 1024


class ConsentRefused(Exception):
    """The call must not be put to a human: it is denied anyway, or its targets cannot be pinned down."""


class Evidence(Enum):
    """What the backend said about a target's content. Absence is only ever reported, never inferred."""
    OK = "ok"
    ABSENT = "absent"
    BINARY = "binary"
    OVERSIZED = "oversized"
    UNREADABLE = "unreadable"


def classify_read(result: ReadResult) -> Evidence:
    if result.not_found:
        return Evidence.ABSENT
    if result._too_large:
        return Evidence.OVERSIZED
    if result.is_binary or result.is_image:
        return Evidence.BINARY
    if result.error or not isinstance(result.content, str):
        return Evidence.UNREADABLE
    return Evidence.OK if _is_text(result.content) else Evidence.BINARY


def _is_text(content: str) -> bool:
    """No NUL, and every byte was UTF-8 (the raw read keeps a stray byte as a lone surrogate)."""
    return "\0" not in content and not any("\ud800" <= ch <= "\udfff" for ch in content)


@dataclass(frozen=True)
class WriteCall:
    """The exact call the execution backend will get, so planning and applying cannot differ."""
    tool_name: str
    path: str = ""
    content: str | None = None
    old_string: str = ""
    new_string: str = ""
    replace_all: bool = False
    patch: str | None = None

    def run(self, file_ops: Any) -> Any:
        if self.patch is not None:
            return file_ops.patch_v4a(self.patch)
        if self.content is not None:
            return file_ops.write_file(self.path, self.content)
        return file_ops.patch_replace(self.path, self.old_string, self.new_string, self.replace_all)

    def operations(self) -> list[PatchOperation]:
        """Every entry the call names, as patch operations (parsed exactly as the patch applier does)."""
        if self.patch is None:
            return [PatchOperation(OperationType.UPDATE, self.path)]
        operations, error = parse_v4a_patch(self.patch)
        if error:
            raise ConsentRefused(f"Failed to parse patch: {error}")
        return operations

    def proposed_bytes(self) -> int:
        return sum(len(text) for text in (self.content, self.new_string, self.patch) if text)


@dataclass(frozen=True)
class Resolution:
    """How the task resolved each raw path: raw -> (target with links followed, entry with a last link kept)."""
    paths: Mapping[str, tuple[str | None, str | None]]
    host_paths: bool

    def entries(self) -> list[str]:
        """Directory entries to pin beside the call's own paths. Only a host backend's paths are resolved
        here, so only there can a raw name be a link the call would otherwise bypass."""
        return [entry for _target, entry in self.paths.values() if entry] if self.host_paths else []


@dataclass(frozen=True)
class _Mutation:
    kind: str
    paths: tuple[str, ...]
    sha256: str | None
    change: FileChange


class _DryRun:
    """The file operations of a plan: reads go to the backend (bounded), mutations only to an overlay."""

    def __init__(self, file_ops: Any) -> None:
        self._real = file_ops
        self._budget = MAX_PREVIEW_CALL_BYTES
        self._reads: dict[str, ReadResult] = {}
        self._overlay: dict[str, str | None] = {}  # key -> text on disk by now; None = removed
        self.read_sha256: set[tuple[str, str]] = set()
        self.refused: str | None = None  # the write would be refused anyway: nothing to ask about
        self.mutations: list[_Mutation] = []
        self.env = getattr(file_ops, "env", None)
        self.cwd = getattr(file_ops, "cwd", None)

    def _expand_path(self, path: str) -> str:
        return self._real._expand_path(path)

    def entry_write_denied(self, path: str, verb: str) -> str | None:
        return self._real.entry_write_denied(path, verb=verb)

    def read_file_raw(self, path: str) -> ReadResult:
        key = _overlay_key(path, self)
        if key in self._overlay:
            text = self._overlay[key]
            return ReadResult(error=f"File not found: {path}", not_found=True) if text is None \
                else ReadResult(content=_strip_bom(text)[0])
        if key not in self._reads:
            self._reads[key] = self._first_read(path)
        return self._reads[key]

    def _first_read(self, path: str) -> ReadResult:
        result = self._real.read_file_raw(path, max_bytes=min(MAX_PREVIEW_FILE_BYTES, self._budget))
        if classify_read(result) is Evidence.OK:
            self._budget -= len(result.content.encode("utf-8"))
            if result._content_sha256:
                self.read_sha256.add((self._expand_path(path), result._content_sha256))
        elif not result.error:  # an image, or text with NUL or undecodable bytes: nothing to show
            return ReadResult(error=f"{path}: binary content", is_binary=True)
        return result

    def _before(self, path: str) -> str | None:
        read = self.read_file_raw(path)
        return read.content if classify_read(read) is Evidence.OK else None

    def write_file(self, path: str, content: str, pre_content: str | None = None) -> WriteResult:
        if not _is_text(content):
            return WriteResult(error=f"{path}: the proposed content is not text")
        read = self.read_file_raw(path)
        if classify_read(read) not in (Evidence.OK, Evidence.ABSENT):
            return WriteResult(error=read.error)
        key, before = _overlay_key(path, self), self._before(path)
        on_disk = None
        if key in self._overlay:
            text = self._overlay[key] or ""
            on_disk = (_has_bom(text), pre_content, _detect_line_ending(text))
        prepared = self._real.prepare_write(path, content, pre_content, on_disk=on_disk)
        if not isinstance(prepared, PreparedWrite):
            self.refused = prepared.error or f"{path} cannot be written"
            return prepared
        self._overlay[key] = prepared.content
        after = prepared.content if before is None else _strip_bom(prepared.content)[0]
        self._record("write", (prepared.path,), FileChange(display_path(prepared.path), before, after), prepared.data)
        return WriteResult(bytes_written=len(prepared.data))

    def delete_file(self, path: str) -> WriteResult:
        expanded, read = self._expand_path(path), self.read_file_raw(path)
        shown = classify_read(read) is Evidence.OK
        self._overlay[_overlay_key(path, self)] = None
        self._record("delete", (expanded,), FileChange(
            display_path(expanded), read.content if shown else None, None, shown=shown))
        return WriteResult()

    def move_file(self, src: str, dst: str) -> WriteResult:
        source, target, text = self._expand_path(src), self._expand_path(dst), self._before(src)
        self._overlay[_overlay_key(dst, self)] = text or ""
        self._overlay[_overlay_key(src, self)] = None
        self._record("move", (source, target), FileChange(
            display_path(target), text, text, source=display_path(source)))
        return WriteResult()

    def _record(self, kind: str, paths: tuple[str, ...], change: FileChange, data: bytes | None = None) -> None:
        self.mutations.append(_Mutation(kind, paths, None if data is None else hashlib.sha256(data).hexdigest(), change))

    def patch_replace(self, path: str, old_string: str, new_string: str, replace_all: bool = False) -> PatchResult:
        read = self.read_file_raw(path)
        if classify_read(read) is not Evidence.OK:
            return PatchResult(error=read.error)
        plan = self._real.plan_replace(path, old_string, new_string, replace_all, max_bytes=MAX_PREVIEW_FILE_BYTES)
        if not isinstance(plan, ReplacePlan):
            return plan
        self.read_sha256.add((plan.path, plan.read_sha256))
        written = self.write_file(plan.path, plan.new_content, pre_content=plan.raw_content)
        return PatchResult(success=not written.error, error=written.error)

    def patch_v4a(self, patch_content: str) -> PatchResult:
        operations, error = parse_v4a_patch(patch_content)
        return PatchResult(error=error) if error else apply_v4a_operations(operations, self)


def _backend_identity(file_ops: Any, host_paths: bool) -> tuple[Any, ...]:
    """The machine a path means something on. The host is itself whichever env object fronts it; a sandbox is
    its live environment, plus the directory its relative paths hang off."""
    env = getattr(file_ops, "env", None)
    return ("host",) if host_paths else (env, getattr(env, "cwd", None) or getattr(file_ops, "cwd", None))


@dataclass
class _Plan:
    call: WriteCall
    resolution: Resolution
    backend: tuple[Any, ...]
    entries: dict[str, EntrySnapshot]
    mutations: list[_Mutation] | None  # None: not fully previewable, so only the entries are bound
    preview: dict[str, Any] = field(default_factory=dict)


def _snapshot(file_ops: Any, path: str, known: EntrySnapshot | None = None) -> EntrySnapshot:
    try:
        snapshot = file_ops.entry_snapshot(path, known.resolved if known else None)
    except Exception as exc:  # health: allow BLE001 -- any backend failure means the entry is unidentified
        return EntrySnapshot(error=f"{path}: {type(exc).__name__}")
    return snapshot if isinstance(snapshot, EntrySnapshot) else EntrySnapshot(error=f"{path}: no answer")


def _refuse_denied(operations: list[PatchOperation], file_ops: Any) -> None:
    """Hard write denials for the paths as the backend will open them, before anything is read."""
    for op in operations:
        if op.operation in (OperationType.DELETE, OperationType.MOVE):
            verb = op.operation.value.title()
            denials = [file_ops.entry_write_denied(p, verb=verb) for p in (op.file_path, op.new_path) if p]
        else:
            denials = [get_write_denied_error(file_ops._expand_path(op.file_path))]
        if denied := next(filter(None, denials), None):
            raise ConsentRefused(denied)


def _refuse_unreadable(paths: list[str]) -> None:
    """Read denials for every path, before any is opened: what may not be read can be neither shown nor
    fingerprinted. Where a path leads is checked by the backend's ``entry_snapshot``."""
    if denied := next(filter(None, map(get_read_block_error, paths)), None):
        raise ConsentRefused(
            f"BLOCKED: this change needs approval, but it cannot be reviewed. {denied} Leave that file out "
            "of the call. Nothing was modified.")


def _bind(paths: list[str], file_ops: Any) -> dict[str, EntrySnapshot]:
    entries: dict[str, EntrySnapshot] = {}
    for path in paths:
        snapshot = _snapshot(file_ops, path)
        if snapshot.error or snapshot.target_kind not in ("file", "absent"):
            why = snapshot.error or f"{path} is not a regular file"
            raise ConsentRefused(
                f"BLOCKED: this change needs approval, but {why}. A change that cannot be pinned to its "
                "exact target is not put to the user. Nothing was modified.")
        entries[path] = snapshot
    return entries


def _change_verb(call: WriteCall, operations: list[PatchOperation], entries: dict[str, EntrySnapshot]) -> str:
    kinds = {op.operation for op in operations}
    if call.patch is None:
        return "edit" if next(iter(entries.values())).target_kind == "file" else "create"
    return {OperationType.ADD: "create", OperationType.DELETE: "delete"}.get(
        next(iter(kinds)) if len(kinds) == 1 else OperationType.UPDATE, "edit")


def _build_plan(call: WriteCall, resolution: Resolution, file_ops: Any) -> _Plan:
    operations = call.operations()
    _refuse_denied(operations, file_ops)
    named = [file_ops._expand_path(p) for op in operations for p in (op.file_path, op.new_path) if p]
    paths = list(dict.fromkeys([*named, *resolution.entries()]))
    _refuse_unreadable(paths)
    entries = _bind(paths, file_ops)
    mutations = _dry_run(call, file_ops, entries)
    evidence: dict[str, Any] = {
        "tool_name": call.tool_name, "change": _change_verb(call, operations, entries),
        "paths": list(dict.fromkeys(display_path(p) for p in named))[:MAX_PATHS]}
    if mutations:
        evidence.update(render_changes(m.change for m in mutations))
    preview: dict[str, Any] = {}
    attach_evidence(preview, evidence)
    return _Plan(call, resolution, _backend_identity(file_ops, resolution.host_paths), entries, mutations, preview)


def _dry_run(call: WriteCall, file_ops: Any, entries: dict[str, EntrySnapshot]) -> list[_Mutation] | None:
    """The call's mutations in order, or None when they cannot all be computed within the preview's limits."""
    if call.proposed_bytes() > MAX_PREVIEW_FILE_BYTES:
        return None
    dry = _DryRun(file_ops)
    result = call.run(dry)
    if dry.refused:
        raise ConsentRefused(dry.refused)
    if result.error:
        return None
    if any(entries[path].sha256 != sha for path, sha in dry.read_sha256 if path in entries):
        raise ConsentRefused("BLOCKED: the target changed while its approval was being prepared. Nothing was "
                             "modified; re-read the file and try again.")
    return dry.mutations


class _Guard:
    """Checks each mutation against the plan, on the backend, right before it happens. One mismatch ends the
    call: the steps after it were approved as part of a change that no longer exists."""

    def __init__(self, plan: _Plan, file_ops: Any) -> None:
        self._entries = dict(plan.entries)
        self._expected = None if plan.mutations is None else list(plan.mutations)
        self._ops = file_ops
        self._tripped: str | None = None

    def _related(self, paths: tuple[str, ...]) -> list[str]:
        resolved = {self._entries[p].resolved for p in paths if p in self._entries} - {None}
        return [p for p, entry in self._entries.items() if p in paths or entry.resolved in resolved]

    def _mismatch(self, kind: str, paths: tuple[str, ...], sha256: str | None) -> str | None:
        if any(path not in self._entries for path in paths):
            return "is not part of the approved change"
        if self._expected is not None:
            planned = self._expected.pop(0) if self._expected else None
            if planned is None or (planned.kind, planned.paths, planned.sha256) != (kind, paths, sha256):
                return "would get a different change from the approved one"
        return self._drifted(paths)

    def _drifted(self, paths: tuple[str, ...]) -> str | None:
        """Judged with every other name the call has for the same file: a link beside it counts too."""
        for path in self._related(paths):
            now = _snapshot(self._ops, path, self._entries[path])
            if now.error or now != self._entries[path]:  # unidentified twice is not the same entry twice
                return "changed on disk after it was approved"
        return None

    def refusal(self, kind: str, paths: tuple[str, ...], sha256: str | None) -> str | None:
        if self._tripped is None and (why := self._mismatch(kind, paths, sha256)):
            self._trip(paths, why)
        return self._tripped

    def _trip(self, paths: tuple[str, ...], why: str) -> None:
        self._tripped = (f"BLOCKED: {' -> '.join(paths)} {why}. This step was not applied; "
                         "re-read the file and request approval again.")

    def changed(self, path: str) -> str | None:
        if self._tripped is None and (why := self._drifted((path,))):
            self._trip((path,), why)
        return self._tripped

    def target(self, path: str) -> str | None:
        return self._entries[path].resolved

    def applied(self, paths: tuple[str, ...]) -> None:
        for path in self._related(paths):
            self._entries[path] = _snapshot(self._ops, path, self._entries[path])


class WriteConsent:
    """The approvals of one tool call, across its one retry."""

    def __init__(self) -> None:
        self._plan: _Plan | None = None
        self._prepare: Callable[[], tuple[WriteCall, Resolution, Any]] | None = None
        self._asked: set[str] = set()
        self._asked_before: frozenset[str] = frozenset()

    def begin(self, prepare: Callable[[], tuple[WriteCall, Resolution, Any]]) -> None:
        """Start an attempt. *prepare* gives the freshly resolved call and its backend, only if a gate asks."""
        self._prepare, self._plan = prepare, None
        self._asked_before = frozenset(self._asked)

    def evidence(self, gate: str) -> dict[str, Any]:
        """Called by gate *gate* when it is about to ask a human; one plan serves every gate of an attempt."""
        self._asked.add(gate)
        if self._plan is None:
            assert self._prepare is not None
            self._plan = _build_plan(*self._prepare())
        return self._plan.preview

    def needs_fresh_answer(self, gate: str) -> bool:
        """The change drifted after *gate* was answered in this call: a session/always grant that answer
        stored covers later writes, not a changed version of the one just reviewed."""
        return gate in self._asked_before

    @property
    def asked(self) -> bool:
        return self._plan is not None

    @property
    def lapsed(self) -> bool:
        """This call was approved, drifted, and is about to run again with nobody asked: the target now
        misses every gate, but it is still not the change the user reviewed."""
        return self._plan is None and bool(self._asked_before)

    def drift(self, call: WriteCall, resolution: Resolution, file_ops: Any) -> bool:
        """Under the write locks: is this no longer the change that was approved?"""
        plan = self._plan
        if plan is None:
            return False
        return (call != plan.call or resolution != plan.resolution
                or _backend_identity(file_ops, resolution.host_paths) != plan.backend
                or any(_snapshot(file_ops, path, entry) != entry for path, entry in plan.entries.items()))

    def guard(self, file_ops: Any) -> Any:
        """*file_ops*, held to the approved plan; unchanged when nothing was asked."""
        return file_ops if self._plan is None else file_ops.guarded(_Guard(self._plan, file_ops))


__all__ = ["ConsentRefused", "Evidence", "Resolution", "WriteCall", "WriteConsent", "classify_read"]
