"""Session lifecycle contracts (``tui_gateway/methods_session.py``): create / resume / activate /
close, the live-session snapshot those share, history + compression + undo, mid-turn corrections,
listing/browsing stored rows, spawn-tree snapshots, event replay and the stateless one-shot LLM call.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, RootModel, model_validator

from .base import JsonValue, Params, Result, WireEnum
from .common import (OpenModel, PendingApproval, ProfileParams, PromptCacheMiss, PromptSuggestionSnapshot,
                     SessionLiveInfo, SessionParams, TranscriptMessage, UndoRollbackHint, Usage, VoiceAside)
from .connectors_operation import ConnectionRequestPayload
from .registry import method


# ── shared live-session snapshot ──────────────────────────────────────────────────────────────


class OpenRequestEntry(Result):
    """One unanswered server→client request (``server_requests.Request.snapshot``); the reconnecting
    client re-delivers it to its request handlers."""

    id: str
    method: str
    params: dict[str, JsonValue]


class InflightTurn(Result):
    """``session_auto_continue._inflight_snapshot``: the live (or retained failed) turn a reconnecting
    client rebuilds its bubbles from."""

    assistant: str = ""
    streaming: bool = False
    user: str = ""
    display_kind: str | None = None
    display_metadata: dict[str, JsonValue] | None = None
    corrections: list[str] | None = None
    correction_offsets: list[int] | None = None
    error: str | None = None
    status: str | None = None
    recoverable: bool | None = None
    error_surface: dict[str, JsonValue] | None = None


class QueuedPrompt(Result):
    user: str


class TodoState(Result):
    """``tool_progress._normalize_todo_state``: the authoritative todo snapshot."""

    todos: list[dict[str, JsonValue]]
    revision: int


class AutoContinue(Result):
    """A crash-interrupted turn was scheduled to continue right after this resume."""

    attempt: int
    interrupted_at: float


class LiveSessionStatus(WireEnum):
    idle = "idle"
    starting = "starting"
    waiting = "waiting"
    working = "working"
    streaming = "streaming"  # lazy watch window whose child run is active
    resuming = "resuming"  # deferred hydration in flight


class StreamTextPart(Result):
    kind: Literal["text"]
    text: str


class StreamReasoningPart(Result):
    kind: Literal["reasoning"]
    text: str
    complete: bool | None = None


class StreamToolPart(Result):
    kind: Literal["tool"]
    tool_id: str
    name: str
    status: Literal["running", "complete"]
    context: str | None = None
    preview: str | None = None
    args_text: str | None = None
    labels: list[JsonValue] | None = None
    duration_s: float | None = None
    summary: str | None = None
    error: bool | None = None
    inline_diff: str | None = None
    todos: list[JsonValue] | None = None
    #: ``show_card`` only: the whole card (the call's arguments); ``error`` false once accepted.
    card: dict[str, JsonValue] | None = None


class SessionStreamProjection(Result):
    """Event-published turn only; rich parts are additive, bounded and publication ordered."""
    parts: list[StreamTextPart | StreamReasoningPart | StreamToolPart] | None = None
    thinking: str | None = None
    parts_incomplete: bool | None = None
    start_seq: int
    segments: list[str]
    assistant: str
    status: str
    start: dict[str, JsonValue]
    terminal: dict[str, JsonValue] | None = None
    reasoning: str | None = None
    todo_state: dict[str, JsonValue] | None = None


class SessionStreamSnapshotResult(Result):
    session_id: str  # runtime ID attached to this connection
    stored_session_id: str | None = None
    epoch: str
    baseline_seq: int
    stream: SessionStreamProjection | None
    prompt_suggestion: PromptSuggestionSnapshot | None = None


class LiveSessionSnapshot(Result):
    """Union of ``server._live_session_payload``, ``methods_session._resume_response`` and the
    live-unpersisted resume path; keys only some paths produce are optional."""

    session_id: str
    message_count: int
    messages: list[TranscriptMessage]
    info: SessionLiveInfo
    stream_snapshot: SessionStreamSnapshotResult | None = None
    stored_session_id: str | None = None
    resumed: str | None = None
    session_key: str | None = None
    messages_omitted: bool | None = None
    has_more: bool | None = None
    hydrating: bool | None = None
    running: bool | None = None
    turn_started_at: float | None = None
    started_at: float | None = None
    status: str | None = None  # a LiveSessionStatus value
    inflight: InflightTurn | None = None
    queued: QueuedPrompt | None = None
    pending_approval: PendingApproval | None = None
    open_requests: list[OpenRequestEntry] | None = None
    # The open connection operation (``tools/connectors/live.current``) as its ``connection.request``
    # payload: the card restores with the server's deadline after a reconnect or restart.
    pending_connection: ConnectionRequestPayload | None = None
    todo_state: TodoState | None = None
    auto_continue: AutoContinue | None = None
    prompt_suggestion: PromptSuggestionSnapshot | None = None


# ── session.create ────────────────────────────────────────────────────────────────────────────


class SeedMessage(Params):
    """One create-time transcript row (``session_history._coerce_seed_history``); ``text`` is the
    legacy alias of ``content``; only ``display_kind: "hidden"`` is accepted from the wire. Clients
    forward stored rows verbatim (``_row_id``, ``timestamp``, …) and the coercer drops what it does
    not use, so the row stays open."""

    model_config = Params.model_config | {"extra": "allow"}

    role: str
    content: str | None = None
    text: str | None = None
    display_kind: str | None = None


class SessionCreateParams(ProfileParams):
    cols: int | None = None
    source: str | None = None
    cwd: str | None = None
    # #52589: provenance for ``cwd`` — true only for a deliberate workspace pick;
    # an inherited app-global workspace must yield to a named profile's terminal.cwd.
    cwd_explicit: bool | None = None
    messages: list[SeedMessage] | None = None
    parent_session_id: str | None = None
    title: str | None = None
    model: str | None = None
    provider: str | None = None
    reasoning_effort: str | None = None
    fast: bool | None = None  # presence is the contract: omitted inherits, true pins priority, false pins normal
    service_tier: str | None = None
    close_on_disconnect: bool = False
    hidden: bool = False
    room_plumbing: bool = False
    follow_profile_config: bool = False
    # #65410: stable caller-chosen key so a retried create (response lost in
    # transit) returns the SAME session instead of a duplicate child.
    idempotency_key: str | None = None


class SessionCreateResult(Result):
    session_id: str
    stored_session_id: str
    message_count: int
    messages: list[TranscriptMessage]
    info: SessionLiveInfo


method("session.create", params=SessionCreateParams, result=SessionCreateResult,
       doc="Mint a live session (agent builds after the reply); a DB row appears on the first prompt unless seeded.")


class SessionBranchStoredParams(ProfileParams):
    parent_session_id: str = Field(min_length=1)
    cols: int | None = None
    source: str | None = None
    cwd: str | None = None
    # #65410: the desktop's whole-session branch rides the same create plumbing and
    # now always sends the caller's stable key (its retry path reuses it). Optional
    # so an older client that omits it keeps the historic behaviour.
    idempotency_key: str | None = None


class SessionBranchStoredResult(Result):
    session_id: str
    stored_session_id: str
    message_count: int
    messages_omitted: bool
    info: SessionLiveInfo


method("session.branch_stored", params=SessionBranchStoredParams, result=SessionBranchStoredResult,
       doc="Whole-session branch of a stored parent: the owning backend reads and copies the transcript, "
           "which never crosses the wire (a separate method so an older gateway fails loudly, not with an empty "
           "branch).")


# ── session.resume / activate ─────────────────────────────────────────────────────────────────


class SessionResumeParams(SessionParams):
    """``session_id`` is the STORED id (or an exact title); the reply's ``session_id`` is the runtime id."""

    cols: int | None = None
    source: str | None = None
    lazy: bool = False
    defer_history: bool = False
    omit_messages: bool = False
    omit_info: bool = False
    eager_build: bool = False
    close_on_disconnect: bool = False
    # False: render image parts as "[image]" instead of their data URIs — a remote client reads a
    # transcript in kilobytes instead of re-transmitting every stored attachment (#116511).
    inline_images: bool = True
    limit: int | None = None
    message_limit: int | None = None
    chunked_response: bool = False
    # Ava 3.23 F5 bounded history suffix opt-in (0 = empty-baseline metadata only; >=1 = anchor row id).
    have_row_id: int | None = Field(default=None, strict=True, ge=0, le=9_223_372_036_854_775_807)
    have_cursor: str | None = Field(default=None, min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _validate_delta_cursor_pair(self) -> SessionResumeParams:
        if self.have_cursor is not None and (self.have_row_id is None or self.have_row_id <= 0):
            raise ValueError("have_cursor requires positive have_row_id")
        return self


class SessionResumeResult(LiveSessionSnapshot):
    tip_row_id: int | None = None
    reply_row_id: int | None = None
    history_cursor: str | None = None
    delta_status: Literal["append", "reset"] | None = None
    delta_rows: list[dict[str, JsonValue]] | None = None


class ResponseTransferDescriptor(Result):
    transfer_id: str
    session_id: str
    encoding: Literal["base64-json-utf8"]
    byte_length: int
    chunk_bytes: int
    expires_in: int


class ResponseTransferResult(Result):
    response_transfer: ResponseTransferDescriptor


class SessionResumeWireResult(RootModel[SessionResumeResult | ResponseTransferResult]):
    pass


method("session.resume", params=SessionResumeParams, result=SessionResumeWireResult,
       doc="Attach to a stored session: reuse it if live here, else lazy / deferred / cold / eager rebuild. "
           "chunked_response opts into a bounded immutable transfer for large results.")


class SessionActivateParams(SessionParams):
    cols: int | None = None  # sent by the desktop; the handler keeps the session's current width
    omit_messages: bool = False


class SessionActivateResult(LiveSessionSnapshot):
    pass


method("session.activate", params=SessionActivateParams, result=SessionActivateResult,
       doc="Attach the frontend to a live session without closing the previously focused one.")


# ── listing ───────────────────────────────────────────────────────────────────────────────────


class SessionListParams(ProfileParams):
    title: str | None = None  # exact-title lookup (title as identity); windowless
    limit: int | None = None
    include_hidden: bool = False
    #: Add the scope's ``change_cursor`` (taken before the rows are read).
    change_cursor: bool = False
    #: Delta read: only rows of lineages touched since this cursor, plus ``tombstones``; ``repair``
    #: means the cursor is lost/foreign/expired or too far behind -- do one full read.
    changed_since: str | None = None


class SessionListRow(Result):
    """``methods_session._session_row_summary``; ``resolved_id`` only on a title lookup that followed a
    compression lineage to its tip."""

    id: str
    resolved_id: str | None = None
    title: str = ""
    preview: str = ""
    started_at: float = 0
    message_count: int = 0
    live_message_count: int | None = None
    source: str = ""
    # Durable lineage root of a compressed conversation (REST parity, #66663); None on
    # rows that are not projected compression tips.
    lineage_root_id: str | None = Field(default=None, alias="_lineage_root_id")


class SessionListResult(Result):
    sessions: list[SessionListRow]
    # Present only when the request asked for a cursor (``change_cursor`` / ``changed_since``).
    change_cursor: str | None = None
    tombstones: list[str] | None = None
    repair: bool | None = None


method("session.list", params=SessionListParams, result=SessionListResult,
       doc="Human-facing stored sessions, most recent first (sub-agent / kanban sources denied).")


class SessionMostRecentParams(ProfileParams):
    pass


class SessionMostRecentResult(Result):
    session_id: str | None
    title: str | None = None
    started_at: float | None = None
    source: str | None = None


method("session.most_recent", params=SessionMostRecentParams, result=SessionMostRecentResult,
       doc="Most recent human-facing session; errors fold into a null session_id.")


class SessionActiveListParams(ProfileParams):
    current_session_id: str | None = None


class InboxLatestRun(Result):
    run_id: str
    status: Literal["starting", "thinking", "usingTool", "responding", "waitingForApproval",
                    "waitingForClarification", "complete", "failed", "cancelled"]
    at: float  # persisted updated_at, Unix seconds


class InboxAssistantReply(Result):
    row_id: int
    at: float
    unread: bool
    preview: str | None = None


class SessionActiveItem(Result):
    """``server._session_live_item``."""

    profile: str | None = None
    # Thread-tool launch provenance, not a fork/compression parent or control authority.
    thread_parent_id: str | None = None
    pending_kind: Literal["approval", "clarify", "input"] | None = None
    pending_count: int | None = Field(default=None, ge=1)
    pending_revision: str | None = None
    latest_run: InboxLatestRun | None = None
    last_assistant_reply: InboxAssistantReply | None = None

    current: bool
    id: str
    last_active: float
    message_count: int
    model: str
    preview: str
    session_key: str
    source: str | None = None
    started_at: float
    status: LiveSessionStatus
    title: str


class InboxSummaryScope(Result):
    profile: str | None = None  # null on the unfiltered roster
    pending_scope: Literal["process"]
    pending_complete: bool
    pending_epoch: str | None = None
    replies_complete: bool | None = None  # REST page only; never global history coverage


class SessionActiveListResult(Result):
    sessions: list[SessionActiveItem]
    inbox_summary_scope: InboxSummaryScope | None = None


method("session.active_list", params=SessionActiveListParams, result=SessionActiveListResult,
       doc="Live sessions in this process, insertion order (not a DB browser). Nonempty profile "
           "filters by existing profile; unknown profiles error. Omitted/empty profile lists all profiles.")


# ── stored-row mutation ───────────────────────────────────────────────────────────────────────


class SessionDeleteParams(SessionParams):
    """``session_id`` is the STORED id."""


class SessionDeleteResult(Result):
    deleted: str


method("session.delete", params=SessionDeleteParams, result=SessionDeleteResult,
       doc="Delete a stored session + transcripts; refused while it is live here.")


class SessionTitleParams(SessionParams):
    title: str | None = None  # absent: read; present: set (non-empty)
    # The chat of a Desktop voice call the voice answered itself: the canonical wire carries it as
    # ``session.mutate rename`` + ``voice_chat`` (``persistence.authority.runtime.Rename``); this wire sets the title.
    voice_chat: bool | None = None


class SessionTitleResult(Result):
    title: str
    session_key: str | None = None
    pending: bool | None = None  # True: no row yet, applied on the first turn


method("session.title", params=SessionTitleParams, result=SessionTitleResult,
       doc="Read or set a live session's title; a title set before the row exists is queued.")


class SessionSetHiddenParams(Params):
    """``session_id`` is a live runtime id first, else a stored id / key / title."""

    session_id: str
    hidden: bool
    profile: str | None = None


class SessionSetHiddenResult(Result):
    hidden: bool
    session_key: str


method("session.set_hidden", params=SessionSetHiddenParams, result=SessionSetHiddenResult,
       doc="Set/clear hidden (out of the default list, still resumable by its owner) on a session + lineage.")


class SessionArchiveParams(Params):
    """``session_id`` (or its ``session_key`` alias) is a live runtime id first, else a stored id / key / title."""

    session_id: str | None = None
    session_key: str | None = None
    archived: bool = True
    profile: str | None = None


class SessionArchiveResult(Result):
    archived: bool
    session_key: str


method("session.archive", params=SessionArchiveParams, result=SessionArchiveResult,
       doc="Set/clear archived (soft-hide, messages kept) on a session + lineage; Desktop PATCH parity.")


class SessionWorkspaceMoveParams(ProfileParams):
    session_key: str
    cwd: str


class SessionWorkspaceMoveResult(Result):
    cwd: str
    branch: str | None = None
    git_repo_root: str | None = None


method("session.workspace.move", params=SessionWorkspaceMoveParams, result=SessionWorkspaceMoveResult,
       doc="Re-home a stored session's workspace; git identity is replaced and a live agent follows.")


class SessionCwdSetParams(SessionParams):
    cwd: str


class SessionCwdSetResult(SessionLiveInfo):
    """The refreshed ``session.info`` view (full agent view, or the lazy shape)."""


method("session.cwd.set", params=SessionCwdSetParams, result=SessionCwdSetResult,
       doc="Change a live, idle session's working directory.")


# ── live-session lifecycle ────────────────────────────────────────────────────────────────────


class SessionCloseParams(SessionParams):
    # Explicit /new: the replacement's LIVE id, never an unverified stored-id string.
    # Create it first, then close the predecessor with this reference.
    reset_to_session_id: str | None = None


class SessionCloseResult(Result):
    closed: bool  # False when the runtime id was already gone
    # Plugin ``on_session_finalize`` text for the user; shown out-of-band, never a model turn.
    messages: list[str] = Field(default_factory=list)


method("session.close", params=SessionCloseParams, result=SessionCloseResult,
       doc="Tear down a live session (its stored row stays resumable).")


class SessionBranchParams(SessionParams):
    name: str | None = None
    count: int | None = None  # keep only the first N rows of the source history
    # #65410: the desktop's mid-chat branch retry reuses the SAME key so a
    # lost-response retry returns the SAME child instead of a duplicate.
    idempotency_key: str | None = None


class SessionBranchResult(Result):
    session_id: str
    stored_session_id: str
    title: str
    parent: str
    message_count: int
    messages: list[TranscriptMessage]
    info: SessionLiveInfo


method("session.branch", params=SessionBranchParams, result=SessionBranchResult,
       doc="Fork a live session into a new stored child that shares the parent's history so far.")


class SessionBranchWholeParams(SessionParams):
    name: str | None = None
    # #65410: same retry contract as session.branch.
    idempotency_key: str | None = None


class SessionBranchWholeResult(Result):
    session_id: str
    stored_session_id: str
    title: str
    parent: str
    message_count: int
    messages_omitted: bool
    info: SessionLiveInfo


method("session.branch_whole", params=SessionBranchWholeParams, result=SessionBranchWholeResult,
       doc="session.branch of the whole history without echoing the copied transcript back.")


class UndoIntent(WireEnum):
    RETRY = "retry"
    UNDO = "undo"


class SessionUndoParams(SessionParams):
    # ``retry``: the client resends the dropped turn (Ink /retry), so metrics count a retry, not an undo.
    intent: UndoIntent | None = None


class SessionUndoResult(Result):
    removed: int
    # Present only when checkpoints are on and the undone turns changed files (``rollback.list``'s field).
    undo_hint: UndoRollbackHint | None = None


method("session.undo", params=SessionUndoParams, result=SessionUndoResult,
       doc="Drop the last user turn (and everything after it) from an idle session.")


class SessionSaveParams(SessionParams):
    pass


class SessionSaveResult(Result):
    """Under turn isolation the compute host's result passes through verbatim."""

    file: str | None = None
    model_config = Result.model_config | {"extra": "allow"}


method("session.save", params=SessionSaveParams, result=SessionSaveResult,
       doc="Export the transcript to ~/.hermes/sessions/saved (classic /save).")


class SessionStatusParams(SessionParams):
    pass


class SessionStatusResult(Result):
    output: str


method("session.status", params=SessionStatusParams, result=SessionStatusResult,
       doc="Rendered /status text for the session.")


class SessionHistoryParams(SessionParams):
    pass


class SessionHistoryResult(Result):
    count: int
    messages: list[TranscriptMessage]
    fork_after_row_id: int | None = None


method("session.history", params=SessionHistoryParams, result=SessionHistoryResult,
       doc="The durable display transcript (ancestors included, row ids attached).")


class SessionUsageParams(SessionParams):
    pass


class SessionUsageResult(Usage):
    credits_lines: list[str] | None = None
    credits_usage_window: bool | None = None
    # The route is Nous inference: the /billing topup CTA applies (the balance shows whenever Nous is signed in).
    nous_route: bool | None = None


method("session.usage", params=SessionUsageParams, result=SessionUsageResult,
       doc="Token / context / cost counters for the session (+ Nous credit lines when available).")


class SessionInfoParams(SessionParams):
    pass


method("session.info", params=SessionInfoParams, result=SessionLiveInfo,
       doc="Read-only snapshot of the ``session.info`` event payload (``server._session_info``); a not-yet-built "
           "session answers its lazy route. The approval-bypass readback (``yolo`` / ``approval_mode``).")


class SessionContextBreakdownParams(SessionParams):
    pass


class ContextCategory(Result):
    color: str
    id: str
    label: str
    tokens: int


class ContextFileSource(Result):
    """One row of ``agent.context_file_sources.list_context_file_sources``."""

    label: str
    path: str
    chars: int
    est_tokens: int
    loaded: bool
    status: str


class PromptCacheWindow(Result):
    """``agent.prompt_cache_clock.cache_window``: until when the session's cached prompt prefix is warm.
    ``guaranteed_until``: the whole prefix is warm before it (a documented minimum or a proven tier);
    ``estimated_until``: certainly gone after it; between the two it may still be warm. ``coverage``
    maps each cached tier to its deadline. ``confidence`` is ``proven`` | ``declared`` | ``assumed`` |
    ``unknown``; times are epoch seconds."""

    guaranteed_until: float | None
    estimated_until: float | None
    tier: str | None
    confidence: str
    reason: str
    refreshed_at: float | None = None
    coverage: dict[str, float] = {}
    #: Keep-alives missed on this route (two real misses in a row): nothing is warmed again this session.
    warming_off: bool = False
    #: ``cache_ttl: auto`` on a person's chat still on 5m: it moves to 1h at its first pause over 5 minutes.
    tier_pending: bool = False
    #: A rule learned from this route's own usage (``no-cache`` | ``write-on-hit`` | ``short-lived``).
    learned: str | None = None


class SessionContextBreakdownResult(Result):
    """``agent.context_breakdown.compute_session_context_breakdown`` (empty categories before the agent builds)
    plus the per-file context manifest (empty until the agent exists)."""

    categories: list[ContextCategory]
    context_max: int
    context_percent: int
    context_used: int
    estimated_total: int
    context_estimated: bool
    context_source: str
    model: str
    context_files: list[ContextFileSource] = []
    prompt_cache: PromptCacheWindow | None = None
    prompt_cache_miss: PromptCacheMiss | None = None


method("session.context_breakdown", params=SessionContextBreakdownParams, result=SessionContextBreakdownResult,
       doc="Cursor-style split of the context window by category.")


# ── compression ───────────────────────────────────────────────────────────────────────────────


class CompressionSummary(OpenModel):
    """``agent.manual_compression_feedback.summarize_manual_compression``."""

    noop: bool = False
    aborted: bool = False
    refused_would_grow: bool | None = None
    fallback_used: bool | None = None
    headline: str = ""
    token_line: str = ""
    note: str | None = None


class SessionCompressParams(SessionParams):
    focus_topic: str | None = None


class SessionCompressResult(Result):
    """In-process: the before/after summary + replacement transcript. Compute host: its result passes
    through (hence open) with ``turn_isolation``; a lock held elsewhere answers ``compressed: false``."""

    status: str | None = None  # compressed | aborted | pending
    removed: int | None = None
    before_messages: int | None = None
    after_messages: int | None = None
    before_tokens: int | None = None
    after_tokens: int | None = None
    summary: CompressionSummary | None = None
    usage: Usage | None = None
    info: SessionLiveInfo | None = None
    messages: list[TranscriptMessage] | None = None
    compressed: bool | None = None
    lock_held: bool | None = None
    message: str | None = None
    turn_isolation: bool | None = None
    host_ack: dict[str, JsonValue] | None = None
    model_config = Result.model_config | {"extra": "allow"}


method("session.compress", params=SessionCompressParams, result=SessionCompressResult,
       doc="Manual /compress of an idle session, optionally focused on a topic.")


# ── interrupt / steer / redirect ──────────────────────────────────────────────────────────────


class SessionInterruptParams(SessionParams):
    expected_hosted_task_id: str | None = None  # only interrupt if this hosted task is the running one
    admission_id: str | None = None  # forwarded turn only; never the owner's unrelated turn
    execution_generation: int | None = None
    #: The caller pauses the turn and continues it itself (a hidden ``prompt.submit``): its ``message.complete``
    #: says ``paused``. A plain interrupt (the user's Stop) for the same turn wins.
    resume: bool | None = None


class InterruptStatus(WireEnum):
    interrupted = "interrupted"
    not_interrupted = "not_interrupted"


class SessionInterruptResult(Result):
    status: InterruptStatus
    interrupted: bool | None = None
    turn_isolation: bool | None = None


method("session.interrupt", params=SessionInterruptParams, result=SessionInterruptResult,
       doc="Stop the running turn (and streaming TTS); retires the crash-recovery marker.")


class CorrectionStatus(WireEnum):
    queued = "queued"
    redirected = "redirected"
    rejected = "rejected"


class SessionCorrectionParams(SessionParams):
    text: str
    voice_aside: VoiceAside | None = None
    # ``session.steer`` only: staged media ``[{path, mime}]``, the ``prompt.submit`` attachment shape.
    attachments: list[dict[str, str]] | None = None


class SessionCorrectionResult(Result):
    status: CorrectionStatus
    text: str
    input_id: str | None = None


method("session.steer", params=SessionCorrectionParams, result=SessionCorrectionResult,
       doc="Inject text into the next tool result without interrupting the turn.")
method("session.redirect", params=SessionCorrectionParams, result=SessionCorrectionResult,
       doc="Redirect the active turn (queued for the next turn while the agent is still building).")


# ── spawn trees ───────────────────────────────────────────────────────────────────────────────


class SpawnTreeSaveParams(ProfileParams):
    subagents: list[dict[str, JsonValue]]
    session_id: str | None = None  # stored key; "default" when absent
    started_at: float | None = None
    finished_at: float | None = None
    label: str | None = None


class SpawnTreeSaveResult(Result):
    path: str
    session_id: str


method("spawn_tree.save", params=SpawnTreeSaveParams, result=SpawnTreeSaveResult,
       doc="Persist a finished delegation tree snapshot under the session's spawn-trees dir.")


class SpawnTreeListParams(ProfileParams):
    session_id: str | None = None
    cross_session: bool = False
    limit: int | None = None


class SpawnTreeEntry(OpenModel):
    """Index row (``server._append_spawn_tree_index``) or a legacy file scan."""

    path: str
    session_id: str | None = None
    started_at: float | None = None
    finished_at: float | None = None
    label: str = ""
    count: int = 0


class SpawnTreeListResult(Result):
    entries: list[SpawnTreeEntry]


method("spawn_tree.list", params=SpawnTreeListParams, result=SpawnTreeListResult,
       doc="Saved spawn-tree snapshots, newest first.")


class SpawnTreeLoadParams(ProfileParams):
    path: str


class SpawnTreeLoadResult(Result):
    """The snapshot file as written by ``spawn_tree.save`` (open: the file is the contract)."""

    session_id: str | None = None
    started_at: float | None = None
    finished_at: float | None = None
    label: str | None = None
    subagents: list[dict[str, JsonValue]] = Field(default_factory=list)
    model_config = Result.model_config | {"extra": "allow"}


method("spawn_tree.load", params=SpawnTreeLoadParams, result=SpawnTreeLoadResult,
       doc="Read one saved spawn-tree snapshot (path must be under the spawn-trees root).")


# ── terminal / event replay ───────────────────────────────────────────────────────────────────


class TerminalResizeParams(SessionParams):
    cols: int | None = None


class TerminalResizeResult(Result):
    cols: int


method("terminal.resize", params=TerminalResizeParams, result=TerminalResizeResult,
       doc="Record the client's column width for server-side rendering.")


class SessionStreamSnapshotParams(SessionParams):
    chunked_response: bool = False


class SessionStreamSnapshotWireResult(RootModel[SessionStreamSnapshotResult | ResponseTransferResult]):
    pass


method("session.stream.snapshot", params=SessionStreamSnapshotParams, result=SessionStreamSnapshotWireResult,
       doc="Atomic event-published stream cut. Buffer live frames, replace stream from this cut, "
           "then replay session.events.since(last_seen=baseline_seq). Admit only newer seq in this "
           "runtime/epoch; on truncation or epoch change rebuild. No durable-history watermark implied.")


class SessionEventsSinceParams(SessionParams):
    last_seen: int | None = None
    chunked_response: bool = False
    # Accepted and ignored. Legacy seqs are per process, and the client compares the answer's
    # ``epoch`` with the process epoch from ``gateway.ready``. Clients that still send that
    # process epoch here must replay; any other unknown key stays refused.
    replay_epoch: str | None = None


class SessionEventsSinceResult(Result):
    events: list[dict[str, JsonValue]]  # recorded event frames' ``params`` objects
    latest_seq: int
    truncated: bool
    count: int
    epoch: str
    open_requests: list[OpenRequestEntry]


class SessionEventsSinceWireResult(RootModel[SessionEventsSinceResult | ResponseTransferResult]):
    pass


method("session.events.since", params=SessionEventsSinceParams, result=SessionEventsSinceWireResult,
       doc="Replay events after a seq watermark on WS reconnect; truncated means refetch state.")


class ResponseTransferParams(SessionParams):
    transfer_id: str


class ResponseTransferReadParams(ResponseTransferParams):
    offset: int


class ResponseTransferReadResult(Result):
    transfer_id: str
    offset: int
    data: str
    next_offset: int
    eof: bool


class ResponseTransferReleaseResult(Result):
    released: bool


method("session.response.read", params=ResponseTransferReadParams, result=ResponseTransferReadResult,
       doc="Read a bounded base64 chunk of an immutable recovery result, owned by this exact runtime and connection.")
method("session.response.release", params=ResponseTransferParams, result=ResponseTransferReleaseResult,
       doc="Release a completed or cancelled recovery transfer; expiry and disconnect also release it.")


class SessionEventsStatsParams(ProfileParams):
    pass


class SessionEventsStatsResult(Result):
    """``event_replay.replay_stats``."""

    sessions: int
    events: int
    bytes: int
    max_per_session: int
    max_bytes_per_session: int
    max_bytes_process: int


method("session.events.stats", params=SessionEventsStatsParams, result=SessionEventsStatsResult,
       doc="Replay-buffer occupancy telemetry (ops/debug).")


# ── one-shot LLM ──────────────────────────────────────────────────────────────────────────────


class LlmOneshotParams(ProfileParams):
    """Needs a ``template`` or ``instructions`` / ``input``; a live ``session_id`` lends its model."""

    template: str | None = None
    instructions: str | None = None
    input: str | None = None
    variables: dict[str, JsonValue] | None = None
    task: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    session_id: str | None = None


class LlmOneshotResult(Result):
    text: str


method("llm.oneshot", params=LlmOneshotParams, result=LlmOneshotResult,
       doc="Stateless one-shot LLM completion (titles, ideas) on the session's or the task backend.")

