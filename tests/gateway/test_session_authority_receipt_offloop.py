"""Regression (NousResearch/hermes-agent#145022 field data): SessionAuthority.receipt must
not run the admission read on the gateway event loop.

Kanban workers poll this route while a card runs; on a multiplex host (21 profiles, one
gateway in the field report) the synchronous store read held the shared owner loop long
enough to miss the liveness probe and trigger exit-75 self-kills. The sibling claim/cancel
paths already read through asyncio.to_thread; a regression that pulls receipt back on-loop
must fail here."""
import asyncio
import threading
import types
from concurrent.futures import ThreadPoolExecutor

from gateway.session_authority import SessionAuthority
from persistence.core.aio import AwaitableStore


def test_receipt_reads_the_admission_off_the_event_loop():
    seen = {}

    class _Admissions:
        def receipt_metadata(self, *, admission_id):
            seen['thread'] = threading.get_ident()
            seen['admission_id'] = admission_id
            return {'target_session_id': 's1', 'principal_id': 'p1', 'status': 'terminal'}

    persistence = types.SimpleNamespace(admissions=_Admissions(), executor=ThreadPoolExecutor(max_workers=1))
    persistence.aio = AwaitableStore(persistence)
    authority = types.SimpleNamespace(
        authorize=lambda *args: None,
        persistence=persistence,
        sessions={'s1': types.SimpleNamespace(settling={}, shown={},
                                              event_stream=types.SimpleNamespace(lock=threading.Lock()))},
        _receipt=lambda row: row)
    actor = types.SimpleNamespace(subject='p1', capabilities={'session:submit', 'session:control'})
    ref = types.SimpleNamespace(session_id='s1')

    try:
        receipt = asyncio.run(SessionAuthority.receipt(authority, actor, ref, 'adm-1'))
    finally:
        persistence.executor.shutdown(wait=True)

    assert receipt['status'] == 'terminal'
    assert seen['admission_id'] == 'adm-1'
    # asyncio.run drives the coroutine on THIS thread, so an off-loop read lands on a
    # different ident; a synchronous read (the stall) would record this thread's ident.
    assert seen['thread'] != threading.get_ident()


def test_claim_ready_publishes_pending_off_the_event_loop():
    """Regression (fork #354): claiming a turn (or returning a held claim) in
    session_queue_batch.claim_ready must publish pending rows through
    _publish_pending_async, never synchronous _publish_pending on the event loop."""
    from dataclasses import dataclass
    import pytest
    from gateway import session_queue_batch

    @dataclass
    class _Claimed:
        admission_id: str = 'adm-1'
        request_id: str = 'req-1'
        generation: int = 1
        status: str = 'claimed'
        payload: dict = None
        batch: tuple = ()

    for held in (False, True):
        loop_thread = threading.get_ident()
        seen_threads: list[int] = []
        sync_publish_called = False
        claimed_record = _Claimed(payload={'text': 'hi'})

        class _Admissions:
            def list(self, *, session_id, pending_only=True):
                seen_threads.append(threading.get_ident())
                return []

            def claim(self, **kwargs):
                return claimed_record

        persistence = types.SimpleNamespace(admissions=_Admissions(), executor=ThreadPoolExecutor(max_workers=1))
        persistence.aio = AwaitableStore(persistence)
        live = types.SimpleNamespace(
            event_stream=types.SimpleNamespace(lock=threading.Lock(), execution={}, publish=lambda *a, **k: None),
            held_requests={'req-1'} if held else set(),
            hold_successors={},
            mutations=set(),
            rescan=True,
        )

        def _fail_sync_publish(_ref):
            nonlocal sync_publish_called
            sync_publish_called = True
            raise AssertionError("synchronous _publish_pending called on the event loop")

        async def _publish_pending_async(ref):
            await persistence.aio.call(persistence.admissions.list, session_id=ref.session_id, pending_only=True)

        async def _return_claim(_store, _claimed):
            return None

        authority = types.SimpleNamespace(
            epoch='ep-1',
            persistence=persistence,
            sessions={'s1': live},
            mutations=set(),
            gate_refusal=lambda: None,
            _require_admission_open=lambda: None,
            _publish_pending=_fail_sync_publish,
            _publish_pending_async=_publish_pending_async,
            _stamp_claim=lambda ref, lv, row, *, publish=True: (
                _fail_sync_publish(ref) if publish else row
            ),
            _return_claim=_return_claim,
        )
        ref = types.SimpleNamespace(session_id='s1')
        prepared = {'admission_id': 'adm-1', 'request_id': 'req-1', 'payload': {'text': 'hi'}}

        try:
            result = asyncio.run(session_queue_batch.claim_ready(authority, persistence, ref, live, prepared, []))
        finally:
            persistence.executor.shutdown(wait=True)

        if held:
            assert result == 'held'
        else:
            assert result is not None and result['admission_id'] == 'adm-1'
        assert not sync_publish_called
        assert seen_threads and all(tid != loop_thread for tid in seen_threads)
