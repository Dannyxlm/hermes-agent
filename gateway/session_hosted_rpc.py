"""Private hosted-room producer over the gateway's canonical local-session FIFO.

One instance belongs to a durable room/member/profile binding. The service supplies
its principal and current-membership check; neither is taken from RPC payloads.
"""
from __future__ import annotations

import asyncio
from contextlib import aclosing
from dataclasses import asdict, replace
from functools import partial
import hashlib
import json
import logging
from types import SimpleNamespace

from gateway.owner_identity import same_owner
from gateway.session_contract import SessionRef, Submission
from gateway.session_persistence import authority_persistence
from persistence.core.errors import AuthorityRefusal
from persistence.gateway.hosted_rooms import HostedTaskIdentity

_RESULTLESS_OUTCOMES = frozenset({'interrupted', 'cancelled'})
# Encoded receipts per ``results`` read; under the 512 KiB private-socket response line.
_RESULTS_BUDGET_BYTES = 384 * 1024
# Stored answers read per worker hop: a room session keeps every admission, and one hop per row would
# make a long room's poll wait on the thread pool hundreds of times.
_ANSWERS_PER_READ = 32

logger = logging.getLogger(__name__)


class HostedRoomAuthorityRPC:
    accepts_attachments = True  # submit resolves event-bound bytes per member

    def __init__(self, authority, loop, *, room_id, member_id, profile, principal,
                 authorize, hosted_guard=None, timeout=30):
        self.authority, self.loop = authority, loop
        self.room_id, self.member_id, self.profile = room_id, member_id, profile
        self.principal, self.authorizer, self.timeout = principal, authorize, timeout
        self.hosted_guard = hosted_guard  # (task, generation) -> the admission's hosted member check
        self.callbacks = {}
        self.delivering = {}  # admission id -> the task running its popped callback in a worker
        binding = json.dumps([room_id, member_id, profile], separators=(',', ':'))
        self.creation_id = 'hosted:' + hashlib.sha256(binding.encode()).hexdigest()
        from persistence.authority.bindings import local_session_id
        self.ref = SessionRef(authority.profile_id, local_session_id(
            authority.profile_id, principal.subject, self.creation_id))

    def _call(self, operation, **params):
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            raise AuthorityRefusal('invalid_params')
        if not self.loop.is_running():
            raise AuthorityRefusal('runtime_draining')
        future = asyncio.run_coroutine_threadsafe(self._dispatch(operation, params), self.loop)
        # A timeout is ambiguous: never cancel an admission or claim not_admitted.
        return future.result(self.timeout)

    async def _dispatch(self, operation, params):
        from gateway.session_authorities import owner_scope
        with owner_scope(self.authority):
            return await self._dispatch_owned(operation, params)

    async def _dispatch_owned(self, operation, params):
        if (params.get('profile', self.profile) != self.profile
                or self.principal.profile_id != self.authority.profile_id):
            raise AuthorityRefusal('profile_mismatch')
        if (params.get('source', 'bot_room') != 'bot_room'
                or params.get('session_id', self.ref.session_id) != self.ref.session_id
                or params.get('title', f'Group: {self.room_id}') != f'Group: {self.room_id}'):
            raise AuthorityRefusal('permission_denied')
        task, generation = params.get('task'), params.get('execution_generation')
        if operation == 'submit' and (not isinstance(task, HostedTaskIdentity)
                or task.room_id != self.room_id or type(generation) is not int or generation < 1):
            raise AuthorityRefusal('invalid_params')
        if self.authorizer(operation, task, generation) is not True:
            raise AuthorityRefusal('permission_denied')
        return await getattr(self, '_' + operation)(params)

    async def _stored_session(self):
        return await asyncio.to_thread(authority_persistence(self.authority).sessions.get, self.ref.session_id)

    async def _resolve_exact(self, params):
        if await self._stored_session() is None:
            return None
        return await self._resume(params)

    async def _create(self, params):
        store = authority_persistence(self.authority)
        if await self._stored_session() is not None:
            return await self._resume(params)
        from gateway.run import _load_gateway_config, _resolve_gateway_model
        from gateway.session_policy import build_policy
        from gateway.session_local import commit_local_session, stage_local_session
        from gateway.session_local_recovery import restore_created_session
        from gateway.session_runtime_workers import tracked_write
        from agent.skill_utils import parse_config_string_list
        private = {}
        config = _load_gateway_config()
        # A room has no clarification reply (group controls expose approvals only), so a member
        # turn that called clarify would block for clarify_timeout with its question unseen. As
        # for cron, freeze it out; the member asks its question in the room reply instead.
        agent = dict(config.get('agent') or {})
        agent['disabled_toolsets'] = sorted(
            set(parse_config_string_list(agent.get('disabled_toolsets'))) | {'clarify'})
        policy = build_policy({'source': 'gui'}, {**config, 'agent': agent}, private_secrets=private)
        policy = replace(policy, source='bot_room', platform='bot_room',
                         model=policy.model or _resolve_gateway_model(policy.config()),
                         toolsets=tuple(sorted(set(policy.toolsets) | {'bot_room'})))
        staged = stage_local_session(self.authority, self.principal, {'request_id': self.creation_id},
                                     trusted_policy=policy, trusted_secrets=private)
        # Creation commit and label run off the owner loop (N90); a concurrent duplicate converges.
        if isinstance(staged, dict):
            await tracked_write(self.authority, partial(
                commit_local_session, store, epoch=self.authority.epoch, receipt=staged))
            await restore_created_session(self.authority, staged['session_id'])
        await tracked_write(self.authority, partial(
            store.hosted_rooms.label_room_session, epoch=self.authority.epoch, session_id=self.ref.session_id,
            title=f'Group: {self.room_id}'))
        return await self._resume(params)

    async def _resume(self, params):
        self.authority.authorize(self.principal, self.ref, 'session:read')
        await asyncio.to_thread(self.authority._handle, self.ref)  # not_found once its delete committed
        return {'session_id': self.ref.session_id, 'title': f'Group: {self.room_id}'}

    async def _rows(self):
        self.authority.authorize(self.principal, self.ref, 'session:read')
        return await asyncio.to_thread(self._read_rows)

    def _read_rows(self):
        """Worker: ``(admission row, task, hosted generation)`` for each of this member's turns, oldest first."""
        from gateway.session_authority import admission_row
        rows = [admission_row(row) for row in authority_persistence(self.authority).admissions.list(
            session_id=self.ref.session_id, pending_only=False)]
        result = []
        for row in rows:
            if not same_owner(row['principal_id'], self.principal.subject) or not row['request_id'].startswith('hosted:'):
                continue
            try:
                task, generation = json.loads(row['request_id'][7:])
                identity = HostedTaskIdentity(**task)
                if identity.room_id != self.room_id or type(generation) is not int:
                    raise ValueError('invalid hosted identity')
            except (TypeError, ValueError, KeyError) as exc:
                raise AuthorityRefusal('storage_unavailable') from exc
            result.append((row, identity, generation))
        return result

    def _read_answers(self, admission_ids):
        """Worker: ``(answers, failure)``. Each stored answer's text in order (None: no stored result), up to
        the first read that failed, and that failure: the caller still delivers the turns before it."""
        from gateway.session_results import admission_result
        store, answers = authority_persistence(self.authority), []
        for admission_id in admission_ids:
            try:
                saved = admission_result(store, admission_id)
                answers.append(None if saved is None else saved['result'].get('final_response') or '')
            except Exception as exc:  # health: allow BLE001 -- raised by the caller once earlier turns are delivered
                return answers, exc
        return answers, None

    async def _terminal(self, row, task, generation):
        answers, failure = await asyncio.to_thread(self._read_answers, [row['admission_id']])
        if failure is not None:
            raise failure
        return await self._receipt(answers[0], row, task, generation)

    async def _receipt(self, answer, row, task, generation, *, pruned_ok=False):
        """The receipt of one terminal admission, handed to its terminal callback if one is still owed. Loop
        only: the pop is one loop step, so concurrent reads deliver a turn once. ``pruned_ok``: return None for a settled row whose
        stored result is gone instead of refusing the whole read (see ``_settled_receipts``)."""
        # Unknown discard and queued cancellation never ran: no result exists to recover.
        if answer is None and row['outcome'] not in _RESULTLESS_OUTCOMES:
            if pruned_ok and row['admission_id'] not in self.callbacks:
                return None
            raise AuthorityRefusal('storage_unavailable')
        status = {'completed': 'settled', 'interrupted': 'cancelled', 'cancelled': 'cancelled'}.get(row['outcome'], 'failed')
        receipt = {'status': status, 'text': '' if answer is None else answer,
                   'message_id': row['admission_id'], 'settlement_id': row['admission_id'],
                   'task_id': task.task_id, 'execution_generation': generation}
        live = self.authority.sessions.get(self.ref.session_id)
        tools, omitted = live.event_stream.tool_records_for(row['generation']) if live is not None else ([], 0)
        if tools:
            receipt['tools'] = tools  # display-only: the room shows them under the reply, never to a model
            if omitted:
                receipt['tools_omitted'] = omitted
        await self._deliver_receipt(row['admission_id'], receipt)
        return receipt

    async def _deliver_receipt(self, admission_id, receipt):
        """Run the terminal callback owed for this turn, if any, in a worker: it settles the room task and
        prepares the room, all storage. A read that finds another one delivering waits for it, so no poll
        reports the turn over before its task is settled. Tracked and shielded: a cancelled reader never
        loses a callback it popped, and retirement waits for it."""
        while (running := self.delivering.get(admission_id)) is not None:
            await asyncio.wait({running})  # its failure is its own reader's to raise
        callback = self.callbacks.pop(admission_id, None)
        if callback is None:
            return
        from gateway.session_runtime_workers import track_mutation
        task = self.delivering[admission_id] = track_mutation(
            self.authority, asyncio.to_thread(callback, receipt))
        task.add_done_callback(lambda _: self.delivering.pop(admission_id, None))
        await asyncio.shield(task)

    async def _submit(self, params):
        task, generation = params['task'], params['execution_generation']
        request_id = 'hosted:' + json.dumps([asdict(task), generation], sort_keys=True, separators=(',', ':'))
        # Refuse unknown before submit: submit itself schedules the queue on retries.
        if any(row['status'] == 'unknown' for row, _, _ in await self._rows()):
            raise AuthorityRefusal('unknown_execution')
        from gateway.session_hosted_attachments import prepare_before_submit, submission_payload
        from gateway.session_ingress_media import capture_lease
        # One lease from capture through the admission commit: documents ride in the prompt text,
        # so submit's own lease does not hold them, and an older row's release could unlink a
        # shared content-addressed capture in between.
        with capture_lease():
            payload = await asyncio.to_thread(prepare_before_submit, partial(
                submission_payload, self, params['prompt'], params.get('attachments')))
            hosted = self.hosted_guard(task, generation) if self.hosted_guard is not None else None
            receipt = await self.authority.submit(self.principal, Submission(
                request_id, self.ref, payload, 'queue'), hosted=hosted)
        self.callbacks[receipt.admission_id] = params['on_terminal']
        if receipt.status in {'queued', 'started'}:
            waiter = self.authority.waiters.get(receipt.admission_id)
            if waiter is None:
                waiter = self.loop.create_future()
                self.authority.waiters[receipt.admission_id] = waiter
            waiter.add_done_callback(lambda done: self._completed(receipt.admission_id, done))
        if receipt.status == 'terminal':
            await self._deliver_terminal(receipt.admission_id)
        return asdict(receipt)

    async def _deliver_terminal(self, admission_id):
        for row, task, generation in await self._rows():
            if row['admission_id'] == admission_id and row['status'] == 'terminal':
                await self._terminal(row, task, generation)

    def _completed(self, admission_id, future):
        """Done callback of a turn's waiter: runs on the loop, so the durable read is its own task."""
        if future.cancelled() or admission_id not in self.callbacks:
            return
        if future.exception() is not None:
            # A paused FIFO remains queued/unknown; polling or an explicit
            # resolution will publish its eventual durable terminal outcome.
            return
        if self.authorizer('terminal', None, None) is not True:
            self.callbacks.pop(admission_id, None)
            return
        from gateway.session_runtime_workers import track_mutation
        track_mutation(self.authority, self._deliver_completed(admission_id))  # retirement waits for it

    async def _deliver_completed(self, admission_id):
        try:
            await self._deliver_terminal(admission_id)
        except Exception:
            # Nobody awaits this task. A failed read leaves the callback owed: the driver's next poll delivers it.
            logger.warning('Hosted room turn %s settled but its receipt was not delivered', admission_id, exc_info=True)

    async def _settled_receipts(self, rows):
        """``(row, receipt)`` for each terminal row whose receipt is still readable.

        State-meta retention deletes a settled admission's stored result once it is past the
        retry horizon (``RETRY_HORIZON_S``), while a room session keeps every admission row. A
        long-lived room session therefore always holds old completed rows without a result, and
        refusing the whole read for them failed every driver poll of a running turn (it went
        indeterminate, then deferred as member_unavailable). Such a row is skipped: nothing can
        recover or match it any more. A row this instance still holds a terminal callback for
        keeps the strict refusal. Callbacks are per instance, so a fresh instance (a cross-daemon
        producer request, or after a restart) skips any resultless row; retention only removes
        results past the retry horizon, so a fresh turn's result is not expected to be missing.
        """
        settled = [entry for entry in rows if entry[0]['status'] == 'terminal']
        for start in range(0, len(settled), _ANSWERS_PER_READ):
            batch = settled[start:start + _ANSWERS_PER_READ]
            answers, failure = await asyncio.to_thread(self._read_answers, [row['admission_id'] for row, _, _ in batch])
            for (row, task, generation), answer in zip(batch, answers):
                receipt = await self._receipt(answer, row, task, generation, pruned_ok=True)
                if receipt is not None:
                    yield row, receipt
            if failure is not None:
                raise failure

    async def _transcript_target(self):
        """The room session's physical transcript, resolved in a worker and published on the loop. Read again
        when a running turn's compression moved the route meanwhile, and after committing a compression an
        older build left unrecorded."""
        from gateway.session_local_adoption import adopt_before_restore
        from gateway.session_local_recovery import _CatchUpPending
        for attempt in range(3):
            self.authority.authorize(self.principal, self.ref, 'session:read')
            try:
                return await self.authority._prepare_attach(self.ref, True)
            except AuthorityRefusal as exc:
                catch_up = isinstance(exc, _CatchUpPending)
                if attempt == 2 or not (catch_up or exc.reason == 'stale_generation'):
                    raise
                if catch_up:
                    await adopt_before_restore(self.authority, self.ref.session_id)

    async def _history(self, params):
        from gateway.session_local_recovery import prepare_history
        # Authorize (restoring a cold room session) before each read names its live entry: a delete during
        # the awaits answers not_found, never a KeyError.
        authority, ref = self.authority, self.ref
        target = await self._transcript_target()
        # The target is resolved: with no live source, prepare_history does not resolve it again on the loop.
        prepared = await prepare_history(SimpleNamespace(
            persistence=authority_persistence(authority), physical_target=lambda _: target,
            sessions={ref.session_id: SimpleNamespace(source=None)}), ref)
        authority.authorize(self.principal, ref, 'session:read')
        rows, history = await asyncio.to_thread(self._read_history, authority.sessions[ref.session_id], prepared)
        async for _, receipt in self._settled_receipts(rows):
            history.append({**receipt, 'role': 'assistant', 'content': receipt['text']})
        return history

    def _read_history(self, live, prepared):
        """Worker: ``(rows, transcript)``. The target is read again: a compression can have moved it."""
        from gateway.session_local_recovery import local_history, stored_transcript_target
        authority, ref, rows = self.authority, self.ref, self._read_rows()
        target = authority.unless_deleted(ref, lambda: stored_transcript_target(authority, ref, live))
        return rows, authority.unless_deleted(
            ref, lambda: list(local_history(authority, ref, prepared, target=target)))

    async def _results(self, params):
        """Terminal receipts only, never the transcript: one bounded response line.

        ``admission_ids`` narrows the read to the caller's pending callbacks. Each text
        keeps just over the driver's persisted bound, so its own truncation (and notice)
        is unchanged; newest receipts win the byte budget and the rest follow next poll.
        """
        wanted = params.get('admission_ids')
        if wanted is not None and (not isinstance(wanted, list) or len(wanted) > 256
                                   or not all(isinstance(i, str) and i for i in wanted)):
            raise AuthorityRefusal('invalid_params')
        from tui_gateway.hosted_room_driver import MAX_TERMINAL_TEXT_BYTES
        receipts, used = [], 0
        rows = [entry for entry in reversed(await self._rows())
                if wanted is None or entry[0]['admission_id'] in wanted]
        async with aclosing(self._settled_receipts(rows)) as settled:
            async for _, receipt in settled:
                raw = receipt['text'].encode('utf-8')
                if len(raw) > MAX_TERMINAL_TEXT_BYTES:
                    receipt['text'] = raw[:MAX_TERMINAL_TEXT_BYTES + 4].decode('utf-8', 'ignore')
                used += len(json.dumps(receipt))
                if receipts and used > _RESULTS_BUDGET_BYTES:
                    break
                receipts.append(receipt)
        return receipts[::-1]

    async def _info(self, params):
        rows = await self._rows()
        async for _ in self._settled_receipts([entry for entry in rows
                                               if entry[0]['admission_id'] in {*self.callbacks, *self.delivering}]):
            pass  # delivers any terminal callback still owed, and waits for one being delivered
        current = next(((row, task, generation) for row, task, generation in rows if row['status'] in {'started', 'unknown', 'queued'}), None)
        result = {'active': current is not None and current[0]['status'] != 'unknown',
                  'task_id': current[1].task_id if current else None,
                  'execution_generation': current[2] if current else None,
                  'status': current[0]['status'] if current else 'idle'}
        live = self.authority.sessions.get(self.ref.session_id)
        if current is not None and current[0]['status'] == 'started' and live is not None:
            # The member's current tool and last frame, for the room's "scout · terminal · 7s".
            result.update(live.event_stream.progress_for(current[0]['generation']))
        snapshot = await self.authority.attach(self.principal, self.ref, history=False)  # prompts only
        if snapshot.prompts:
            prompt = next((p for p in snapshot.prompts if p.get('kind') == 'approval'), None)
            if prompt:
                result.update(status='waiting_for_approval', pending_approval={
                    **prompt, 'request_id': prompt['prompt_id'],
                    'choices': [c for c in prompt['choices'] if c in {'once', 'deny'}]})
        return result

    async def _interrupt(self, params):
        rows = await self._rows()
        current = next(((row, task) for row, task, _ in rows if row['status'] in {'started', 'unknown', 'queued'}), None)
        if current is None or current[1].task_id != params['expected_task_id']:
            raise AuthorityRefusal('stale_generation')
        row, _ = current
        if row['status'] == 'unknown':
            raise AuthorityRefusal('unknown_execution')
        if row['status'] == 'queued':
            row = await self.authority.cancel_or_claimed(self.principal, self.ref, row['admission_id'])
        if row is not None:
            await self.authority.interrupt(self.principal, self.ref, row['generation'])
        return {'interrupted': True, 'status': 'interrupted'}

    async def _withdraw(self, params):
        """The room cancelled this attempt before it ran: cancel its admission still queued here, so the
        member's queue and its viewers stop showing it (#150885). A row the drain already claimed is
        left to the attempt's own Stop."""
        generation = params['execution_generation']
        if type(generation) is not int or generation < 1 or not isinstance(params.get('expected_task_id'), str):
            raise AuthorityRefusal('invalid_params')
        withdrawn = 0
        for row, task, hosted_generation in await self._rows():
            if (row['status'] == 'queued' and task.task_id == params['expected_task_id']
                    and hosted_generation == generation):
                if await self.authority.cancel_or_claimed(self.principal, self.ref, row['admission_id']) is None:
                    withdrawn += 1
        return {'withdrawn': withdrawn}

    async def _discard(self, params):
        generation = params['execution_generation']
        if type(generation) is not int or generation < 1:
            raise AuthorityRefusal('invalid_params')
        matches = [(row, task) for row, task, hosted_generation in await self._rows()
                   # A terminal row is an earlier discard's committed outcome (interrupted, or the retained
                   # answer it recovered): replaying the exact call returns that same receipt.
                   if row['status'] in {'unknown', 'terminal'}
                   and task.task_id == params['expected_task_id']
                   and hosted_generation == generation]
        if len(matches) != 1:
            raise AuthorityRefusal('stale_generation')
        row, task = matches[0]
        admission_id = row['admission_id']
        # The discarding caller settles the room task from this reply. The attempt's own terminal
        # callback would settle it a second time and, for a local member, re-enter the room's
        # preparation from the loop while the caller waits on this reply. Withdraw it before the first
        # await below: a poll or the turn's own waiter would deliver it in between.
        callback = self.callbacks.pop(admission_id, None)
        try:
            if row['status'] == 'unknown':
                # The public fence is hosted; the canonical CAS uses its own generation.
                await self.authority.resolve_unknown(self.principal, self.ref, admission_id, row['generation'])
                # Resolution commits a retained captured answer as ``completed``, not interrupted:
                # report the outcome it committed, so the room settles that answer, never a cancel.
                rows = await self._rows()
                row = next(r for r, _, _ in rows if r['admission_id'] == admission_id)
            return {**await self._terminal(row, task, generation), 'discarded': True}
        except BaseException:
            if callback is not None:  # no receipt reached the caller: a later poll still owes it
                self.callbacks.setdefault(admission_id, callback)
            raise

    async def _approve(self, params):
        if params['choice'] not in {'once', 'deny'}:
            raise AuthorityRefusal('invalid_params')
        snapshot = await self.authority.attach(self.principal, self.ref, history=False)  # prompts only
        prompt = next((p for p in snapshot.prompts if p.get('prompt_id') == params['request_id']
                       and p.get('kind') == 'approval'), None)
        if prompt is None:
            raise AuthorityRefusal('stale_generation')
        return await self.authority.respond(self.principal, self.ref,
            snapshot.handle.execution_generation, params['request_id'], {'choice': params['choice']})

    def resolve_exact(self, *, profile, title, source):
        return self._call('resolve_exact', profile=profile, title=title, source=source)

    def create(self, *, profile, title, source):
        return self._call('create', profile=profile, title=title, source=source)

    def resume(self, *, profile, session_id, source):
        return self._call('resume', profile=profile, session_id=session_id, source=source)

    def submit(self, *, profile, session_id, prompt, source, task, execution_generation, on_terminal,
               member_id=None, attachments=None):
        # One producer per member binding: a task for another member reached the wrong producer.
        if member_id is not None and member_id != self.member_id:
            raise AuthorityRefusal('permission_denied')
        return self._call('submit', profile=profile, session_id=session_id, source=source,
                          prompt=prompt, task=task, execution_generation=execution_generation, on_terminal=on_terminal,
                          attachments=attachments)

    def history(self, *, profile, session_id, source):
        return self._call('history', profile=profile, session_id=session_id, source=source)

    def results(self, *, profile, session_id, source, admission_ids=None):
        return self._call('results', profile=profile, session_id=session_id, source=source,
                          admission_ids=admission_ids)

    def info(self, *, profile, session_id, source):
        return self._call('info', profile=profile, session_id=session_id, source=source)

    def interrupt(self, *, profile, session_id, source, expected_task_id):
        return self._call('interrupt', profile=profile, session_id=session_id, source=source, expected_task_id=expected_task_id)

    def discard(self, *, profile, session_id, source, expected_task_id, execution_generation):
        return self._call('discard', profile=profile, session_id=session_id, source=source,
                          expected_task_id=expected_task_id, execution_generation=execution_generation)

    def withdraw(self, *, profile, session_id, source, expected_task_id, execution_generation):
        return self._call('withdraw', profile=profile, session_id=session_id, source=source,
                          expected_task_id=expected_task_id, execution_generation=execution_generation)

    def approve(self, *, session_id, request_id, choice):
        return self._call('approve', session_id=session_id, request_id=request_id, choice=choice)
