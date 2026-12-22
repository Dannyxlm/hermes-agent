"""Bounded, redacted approval evidence: diff, paths, reason and requester metadata.

All emitted fields (``tool_name``, ``change``, ``paths``, ``diff``, ``diff_truncated``,
``additions``, ``deletions``, ``reason``, ``requester``) are optional and additive so
older clients ignore them safely.

Order is the security property here. Text is redacted as it exists in the file, whole and without
diff markers, and only then clipped: a ``+`` in front of ``password: x`` hides it from every
line-anchored rule, and a cap that lands inside a key block leaves a body no rule recognises. The
raw lines decide only WHERE the hunks are; what is shown always comes from the redacted copy.
Everything here redacts with ``force=True`` (``security.redact_secrets: false`` does not apply to
approval cards) and fails closed: evidence that cannot be redacted is omitted, never sent raw.
"""

from __future__ import annotations

import contextlib
import difflib
import os
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from agent.delegation_context import get_delegated_child_requester, is_delegated_child_context
from agent.redact import redact_approval_display, redact_sensitive_text

MAX_DIFF_LINES = 200
MAX_DIFF_BYTES = 16 * 1024
MAX_PATHS = 50
MAX_REASON_CHARS = 500
MAX_REQUESTER_FIELD_CHARS = 160

_CONTEXT_LINES = 3
# SequenceMatcher is quadratic on unlucky input. Past these the changed middle is shown as one
# replacement: still exact, just not minimal.
_MAX_MATCH_LINES = 3_000
_MAX_MATCH_PAIRS = 300_000
_NO_NEWLINE = "\\ No newline at end of file"
_MASKED_LINE = "[redacted]"
_DIFF_KEYS = ("diff", "diff_truncated", "additions", "deletions")
_HUNK_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
_URL_TOKEN_RE = re.compile(r"\S*://\S*")

Redactor = Callable[[str], str]


@dataclass(frozen=True)
class FileChange:
    """One file's planned change. ``before``/``after`` None: absent on that side. ``shown`` False: the
    content is not available as evidence (too large, unreadable by policy), so only the entry is named."""
    path: str
    before: str | None
    after: str | None
    source: str | None = None
    shown: bool = True


@dataclass(frozen=True)
class _Line:
    """One line of diff output. ``spanning``: it stands in for part of a secret that covers several lines."""
    marker: str
    text: str
    hunk: int
    spanning: bool = False


def display_path(candidate: str | None) -> str:
    if not isinstance(candidate, str) or not candidate:
        return ""
    with contextlib.suppress(RuntimeError, OSError):
        home = str(Path.home())
        if candidate == home:
            return "~"
        if candidate.startswith(home + os.sep):
            return "~/" + candidate[len(home) + 1:]
    return candidate


# ── Redaction that keeps lines apart ─────────────────────────────────────

def _redact_text(text: str) -> str:
    """Whole-text redaction. Not ``redact_approval_display``: that one also folds blank lines and padding,
    which belongs to a finished display line, not to text whose lines are still being matched up."""
    return redact_sensitive_text(text, force=True)


def _redact_line(line: str, redact: Redactor) -> str:
    """One line on its own. The assignment rules stand down for any text holding a ``://``, so a line that
    mixes a URL and a credential is also judged with the URL taken out."""
    shown = redact(line)
    if "://" in line:
        bare = _URL_TOKEN_RE.sub("[url]", line)
        if (masked := redact(bare)) != bare:
            return masked
    return shown


def _opcodes(a: list[str], b: list[str]) -> list[tuple[str, int, int, int, int]]:
    head = 0
    while head < min(len(a), len(b)) and a[head] == b[head]:
        head += 1
    tail = 0
    while tail < min(len(a), len(b)) - head and a[-1 - tail] == b[-1 - tail]:
        tail += 1
    mid_a, mid_b = a[head:len(a) - tail], b[head:len(b) - tail]
    counts = Counter(mid_b)
    pairs = sum(counts[line] for line in mid_a)
    if max(len(mid_a), len(mid_b)) <= _MAX_MATCH_LINES and pairs <= _MAX_MATCH_PAIRS:
        middle = difflib.SequenceMatcher(None, mid_a, mid_b, autojunk=False).get_opcodes()
    else:
        middle = [("replace", 0, len(mid_a), 0, len(mid_b))]
    codes = [("equal", 0, head, 0, head)] if head else []
    codes += [(tag, i1 + head, i2 + head, j1 + head, j2 + head) for tag, i1, i2, j1, j2 in middle]
    if tail:
        codes.append(("equal", len(a) - tail, len(a), len(b) - tail, len(b)))
    return codes


class _Masks:
    """What each raw line may be shown as, learned from whole-text redaction of every side of a change.

    Shared across sides: a line that is part of a secret in the old file stays masked in the new one,
    where the armor that gave it away may be gone. Lines are known by their text without trailing CRs, so
    neither a CRLF file nor a change of line endings hides a line from its mask."""

    def __init__(self, redact: Redactor) -> None:
        self._redact = redact
        self._shown: dict[str, tuple[str, bool]] = {}

    def learn(self, text: str) -> None:
        raw = [line.rstrip("\r") for line in text.split("\n")]
        masked_text = self._redact("\n".join(raw))
        if not isinstance(masked_text, str):
            raise TypeError("redactor returned no text")
        masked = masked_text.split("\n")
        if len(raw) == len(masked):
            self._shown.update((r, (m, False)) for r, m in zip(raw, masked) if r != m)
            return
        # A multi-line secret collapsed. Only a line proven to have survived is shown as itself.
        for tag, i1, i2, j1, j2 in _opcodes(raw, masked):
            if tag == "equal":
                continue
            paired = i2 - i1 == j2 - j1
            for k in range(i1, i2):
                if raw[k].strip():
                    self._shown[raw[k]] = (masked[j1 + k - i1], False) if paired else (_MASKED_LINE, True)

    def line(self, marker: str, raw: str, hunk: int) -> _Line:
        text = raw.rstrip("\r")
        shown, spanning = self._shown.get(text, (text, False))
        shown = _redact_line(shown, self._redact)
        if not isinstance(shown, str):
            raise TypeError("redactor returned no text")
        if not spanning:
            shown += raw[len(text):]  # a line ending that differs is part of the change
        # Last, so hidden and direction-changing characters are visible and the line stays one line.
        shown = redact_approval_display(shown, force=True).replace("\n", " ")
        return _Line(marker, shown, hunk, spanning)


# ── Rendering ────────────────────────────────────────────────────────────

def _split(text: str | None) -> list[str]:
    """Lines with their ``\\n``; only ``\\n`` separates, so no other character can fake a line break."""
    if not text:
        return []
    lines = [f"{line}\n" for line in text.split("\n")]
    last = lines.pop()[:-1]
    return [*lines, last] if last else lines


def _uniform_crlf(lines: list[str]) -> bool:
    return bool(lines) and all(line.endswith("\r\n") for line in lines if line.endswith("\n"))


class _Grouper(difflib.SequenceMatcher):
    """``difflib``'s hunk grouping over opcodes that are already known."""

    def __init__(self, codes: list[tuple[str, int, int, int, int]]) -> None:
        super().__init__(None, "", "")
        self._codes = codes

    def get_opcodes(self) -> Any:
        return list(self._codes)


def _groups(codes: list[tuple[str, int, int, int, int]]) -> Iterable[list[tuple[str, int, int, int, int]]]:
    """Unified-diff hunks: changes with up to ``_CONTEXT_LINES`` of context either side."""
    return _Grouper(codes).get_grouped_opcodes(_CONTEXT_LINES) if any(c[0] != "equal" for c in codes) else ()


def _range(start: int, stop: int) -> str:
    length = stop - start
    begin = start + 1 if length else start
    return str(begin) if length == 1 else f"{begin},{length}"


class _Renderer:
    def __init__(self, masks: _Masks) -> None:
        self.masks = masks
        self.lines: list[_Line] = []
        self.additions = 0
        self.deletions = 0
        self.incomplete = False
        self._hunk = 0

    def _emit(self, marker: str, raw: str, *, crlf: bool) -> None:
        body = raw.removesuffix("\n")
        self.lines.append(self.masks.line(marker, body.removesuffix("\r") if crlf else body, self._hunk))
        if not raw.endswith("\n"):
            self.lines.append(_Line("", _NO_NEWLINE, self._hunk))

    def _header(self, change: FileChange) -> None:
        old = "/dev/null" if change.before is None and change.shown else f"a/{change.source or change.path}"
        new = "/dev/null" if change.after is None else f"b/{change.path}"
        for marker, name in (("--- ", old), ("+++ ", new)):
            self.lines.append(self.masks.line(marker, name, self._hunk))

    def add(self, change: FileChange) -> None:
        a, b = _split(change.before), _split(change.after)
        codes = _opcodes(a, b)
        if a == b and change.shown and change.source is None and (change.before is None) == (change.after is None):
            return
        self._hunk += 1
        self._header(change)
        if not change.shown:
            self.incomplete = True
            return
        crlf = _uniform_crlf(a + b)
        for group in _groups(codes):
            self._hunk += 1
            old = _range(group[0][1], group[-1][2])
            new = _range(group[0][3], group[-1][4])
            self.lines.append(_Line("", f"@@ -{old} +{new} @@", self._hunk))
            for tag, i1, i2, j1, j2 in group:
                if tag == "equal":
                    for raw in a[i1:i2]:
                        self._emit(" ", raw, crlf=crlf)
                    continue
                for raw in a[i1:i2]:
                    self._emit("-", raw, crlf=crlf)
                for raw in b[j1:j2]:
                    self._emit("+", raw, crlf=crlf)
        self.additions += sum(j2 - j1 for tag, _i1, _i2, j1, j2 in codes if tag != "equal")
        self.deletions += sum(i2 - i1 for tag, i1, i2, _j1, _j2 in codes if tag != "equal")


def _cap_lines(lines: list[_Line]) -> tuple[str, bool]:
    """Clip already-redacted lines to both caps. A cut inside a multi-line secret drops that whole hunk:
    half of its stand-in lines would read as if the rest of the block were ordinary text."""
    kept: list[_Line] = []
    used = 0
    for line in lines:
        encoded = f"{line.marker}{line.text}\n".encode("utf-8", "replace")
        if len(kept) == MAX_DIFF_LINES or used + len(encoded) > MAX_DIFF_BYTES:
            break
        kept.append(line)
        used += len(encoded)
    truncated = len(kept) < len(lines)
    if truncated and kept and kept[-1].spanning and lines[len(kept)].spanning:
        cut_hunk = kept[-1].hunk
        kept = [line for line in kept if line.hunk != cut_hunk]
    elif truncated and used < MAX_DIFF_BYTES // 2 and len(kept) < MAX_DIFF_LINES:
        # One very long line: show its start rather than nothing. It is redacted, so a clip is safe.
        line = lines[len(kept)]
        room = MAX_DIFF_BYTES - used - 1
        clipped = f"{line.marker}{line.text}".encode("utf-8", "replace")[:room].decode("utf-8", "ignore")
        kept.append(_Line("", clipped, line.hunk))
    return "".join(f"{line.marker}{line.text}\n" for line in kept), truncated


def _finish(lines: list[_Line], redact: Redactor) -> tuple[str | None, bool]:
    """Clip, then redact the finished text once more and hold it to the caps again."""
    text, truncated = _cap_lines(lines)
    final = redact(text)
    if not isinstance(final, str):
        return None, False
    if final != text:
        text, cut = _cap_lines([_Line("", line, 0) for line in final.removesuffix("\n").split("\n")])
        truncated = truncated or cut
    return text or None, truncated


def render_changes(changes: Iterable[FileChange], *, redactor: Redactor | None = None) -> dict[str, Any]:
    """The ``diff*`` fields for planned changes, or ``{}`` when they cannot be shown safely."""
    redact = redactor or _redact_text
    changes = list(changes)
    try:
        masks = _Masks(redact)
        for change in changes:
            for text in (change.before, change.after):
                if text:
                    masks.learn(text)
        renderer = _Renderer(masks)
        for change in changes:
            renderer.add(change)
        diff, truncated = _finish(renderer.lines, redact)
    except Exception:  # health: allow BLE001 -- fail-closed: never leak an unredacted diff on a redactor error
        return {}
    if diff is None:
        return {}
    return {"diff": diff, "diff_truncated": truncated or renderer.incomplete,
            "additions": renderer.additions, "deletions": renderer.deletions}


# ── Diffs that arrive already formatted ──────────────────────────────────

def _parse_hunks(raw_diff: str) -> list[tuple[str, str, int]]:
    """``(marker, text, hunk)`` per line. Counted hunks are read by their header, so content that itself
    starts with ``--`` or ``++`` is never taken for a file header; other text is read by first character."""
    out: list[tuple[str, str, int]] = []
    old_left = new_left = hunk = 0
    lines = raw_diff.removesuffix("\n").split("\n")
    for index, line in enumerate(lines):
        first = line[:1]
        if old_left > 0 or new_left > 0:
            if first in ("+", "-", " ") or not line:
                old_left -= first != "+"
                new_left -= first != "-"
                out.append((first or " ", line[1:], hunk))
                continue
            if first != "\\":
                old_left = new_left = 0
        header = _HUNK_RE.match(line)
        if header:
            old_left, new_left = (int(n) if n is not None else 1 for n in header.groups())
            hunk += 1
        following = lines[index + 1] if index + 1 < len(lines) else ""
        previous = lines[index - 1] if index else ""
        file_header = (line.startswith("--- ") and following.startswith("+++ ")) or (
            line.startswith("+++ ") and previous.startswith("--- "))
        if header or file_header or first not in ("+", "-", " "):
            out.append(("", line, hunk))
        else:
            out.append((first, line[1:], hunk))
    return out


def finalize_diff(raw_diff: str, *, redactor: Redactor | None = None) -> tuple[str | None, bool, int, int]:
    """Redact, count and cap a unified diff another producer formatted.

    Each hunk's old side and new side are put back together as plain text first, so a marker can hide
    neither a field nor a key block. Returns ``(diff_or_none, truncated, additions, deletions)``; the diff
    is omitted when redaction fails."""
    if not isinstance(raw_diff, str) or not raw_diff:
        return None, False, 0, 0
    redact = redactor or _redact_text
    parsed = _parse_hunks(raw_diff)
    try:
        masks = _Masks(redact)
        sides: dict[tuple[int, str], list[str]] = {}
        for marker, text, hunk in parsed:
            if not marker and text == _NO_NEWLINE:
                continue
            for side in {"+": "n", "-": "o"}.get(marker, "on"):
                sides.setdefault((hunk, side), []).append(text)
        for side_lines in sides.values():
            masks.learn("\n".join(side_lines))
        diff, truncated = _finish([masks.line(*item) for item in parsed], redact)
    except Exception:  # health: allow BLE001 -- fail-closed: never leak an unredacted diff on a redactor error
        return None, False, 0, 0
    if diff is None:
        return None, False, 0, 0
    counts = Counter(marker for marker, _text, _hunk in parsed)
    return diff, truncated, counts["+"], counts["-"]


# ── Whole-payload fields ─────────────────────────────────────────────────

def _bounded_field(value: Any, limit: int, redact: Redactor, *, first_line: bool = True) -> str | None:
    """*value* redacted WHOLE, then cut to one line and *limit*; None when empty or not redactable."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        shown = redact_approval_display(redact(value), force=True)
    except Exception:  # health: allow BLE001 -- fail-closed: omit the field if redaction fails
        return None
    lines = [line.strip() for line in shown.splitlines() if line.strip()]
    return " ".join(lines[:1] if first_line else lines)[:limit] or None


def sanitize_requester(requester: Any, *, redactor: Redactor | None = None) -> dict[str, str] | None:
    """Validate, redact, then bound optional ``requester`` metadata."""
    if not isinstance(requester, dict):
        return None
    out: dict[str, str] = {}
    if requester.get("kind") in ("agent", "subagent"):
        out["kind"] = requester["kind"]
    for field in ("profile", "name", "task"):
        if shown := _bounded_field(requester.get(field), MAX_REQUESTER_FIELD_CHARS, redactor or _redact_text):
            out[field] = shown
    return out or None


def current_requester() -> dict[str, str] | None:
    """Return sanitized requester metadata when running inside a delegated subagent."""
    if not is_delegated_child_context():
        return None
    return sanitize_requester(get_delegated_child_requester())


def _put(payload: dict[str, Any], key: str, value: Any) -> None:
    if value:
        payload[key] = value
    else:
        payload.pop(key, None)


def sanitize_approval_diff_fields(payload: dict[str, Any], *, redactor: Redactor | None = None) -> None:
    """Redact and bound the optional evidence fields in place, whoever produced them. Idempotent, so the
    queue, the live frame and the pending projection carry the same bytes."""
    redact = redactor or _redact_text
    if "reason" in payload:
        _put(payload, "reason", _bounded_field(payload["reason"], MAX_REASON_CHARS, redact, first_line=False))
    if "paths" in payload:
        raw_paths = payload["paths"] if isinstance(payload["paths"], list) else []
        _put(payload, "paths", [p for p in (_bounded_field(p, 4096, redact) for p in raw_paths[:MAX_PATHS]) if p])
    if "requester" in payload:
        _put(payload, "requester", sanitize_requester(payload["requester"], redactor=redact))
    if "diff" not in payload:
        return
    was_truncated = bool(payload.get("diff_truncated", False))
    prior = [payload.get(key) for key in ("additions", "deletions")]
    diff, truncated, *counted = finalize_diff(payload["diff"], redactor=redact)
    if diff is None:
        for key in _DIFF_KEYS:
            payload.pop(key, None)
        return
    # The producer's counts cover the whole change; the ones counted here only what survived its cap.
    additions, deletions = (
        given if isinstance(given, int) and given >= 0 else seen for given, seen in zip(prior, counted))
    payload.update(diff=diff, diff_truncated=was_truncated or truncated, additions=additions, deletions=deletions)


def attach_evidence(data: dict[str, Any], evidence: dict[str, Any] | None) -> None:
    """Add optional evidence to an approval about to be queued, never over a core key, redacted first."""
    fresh = {key: value for key, value in (evidence or {}).items() if key not in data and value is not None}
    if "requester" not in data and "requester" not in fresh and (requester := current_requester()):
        fresh["requester"] = requester
    sanitize_approval_diff_fields(fresh)
    data.update(fresh)


__all__ = [
    "MAX_DIFF_BYTES", "MAX_DIFF_LINES", "MAX_PATHS", "FileChange", "attach_evidence", "current_requester",
    "display_path", "finalize_diff", "render_changes", "sanitize_approval_diff_fields", "sanitize_requester",
]
