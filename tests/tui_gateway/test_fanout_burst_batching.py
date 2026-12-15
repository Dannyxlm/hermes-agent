"""The per-peer fanout drain sends what is queued as ONE batch on the socket's loop, not one
cross-thread round trip per frame: a producer with no per-frame I/O (an in-process turn streaming
tokens) otherwise outruns a healthy WebSocket and overflows its bounded mailbox
(``session.replay_gap`` mid-turn). Real asyncio loop thread, real FanoutTransport; the socket
only records frames and holds its first send until the test has queued a backlog."""
import asyncio
import threading

from tests.waiting import wait_until
from tui_gateway.transport import FanoutTransport


class _LoopSocket:
    """Duck-typed like WSTransport: its async sends complete on ``_loop``."""

    def __init__(self, loop):
        self._loop = loop
        self.frames = []
        self.sends = 0
        self.first_send_started = threading.Event()
        self.release = asyncio.Event()
        self.closed = False

    async def _send(self, frames):
        self.sends += 1
        self.first_send_started.set()
        await self.release.wait()
        self.frames.extend(frames)
        return True

    async def write_async(self, frame):
        return await self._send([frame])

    async def write_many_async(self, frames):
        return await self._send(list(frames))

    def write(self, frame):
        raise AssertionError('a loop-bound socket is written from its loop, not the drain thread')

    def abort(self):
        self.closed = True

    close = abort


def _delta(index):
    return {'jsonrpc': '2.0', 'method': 'event', 'params': {
        'type': 'message.delta', 'session_id': 's', 'payload': {'text': str(index)}}}


def test_the_drain_sends_a_queued_backlog_as_one_batch():
    loop = asyncio.new_event_loop()
    runner = threading.Thread(target=loop.run_forever, daemon=True)
    runner.start()
    try:
        socket = _LoopSocket(loop)
        fanout = FanoutTransport(socket)
        gaps = []
        fanout.write(_delta(0), overflow=lambda transport: gaps.append(transport) or None)
        assert socket.first_send_started.wait(10), 'the drain never reached the socket'
        backlog = FanoutTransport._MAX_PENDING_FRAMES - 1
        for index in range(1, backlog + 1):
            fanout.write(_delta(index), overflow=lambda transport: gaps.append(transport) or None)
        loop.call_soon_threadsafe(socket.release.set)
        wait_until(lambda: len(socket.frames) == backlog + 1, timeout=30, what='the backlog delivered')
        assert not gaps and not socket.closed
        assert [f['params']['payload']['text'] for f in socket.frames] == [str(i) for i in range(backlog + 1)]
        # One send in flight when the backlog formed, then the whole backlog in one batch (a
        # per-frame drain makes ``backlog + 1`` sends, one loop round trip each).
        assert socket.sends <= 2, f'{socket.sends} socket round trips for {backlog + 1} frames'
    finally:
        loop.call_soon_threadsafe(loop.stop)
        runner.join(5)
        loop.close()


def test_a_viewer_a_turn_of_streamed_text_behind_keeps_its_subscription():
    """A viewer stalled for a whole long reply (thousands of few-hundred-byte deltas, well under the
    byte cap) is behind, not stuck: it keeps its subscription and gets every frame in order. A
    frame-count cap tuned for big frames dropped it after 256, and a `chat -q` turn then ended
    `session_replay_gap` on a merely loaded host."""
    loop = asyncio.new_event_loop()
    runner = threading.Thread(target=loop.run_forever, daemon=True)
    runner.start()
    try:
        socket = _LoopSocket(loop)
        fanout = FanoutTransport(socket)
        gaps = []
        fanout.write(_delta(0), overflow=lambda transport: gaps.append(transport) or None)
        assert socket.first_send_started.wait(10), 'the drain never reached the socket'
        behind = 3000  # ~12 KB of reply streamed 8 characters at a time, ~1 MB of frames
        for index in range(1, behind + 1):
            fanout.write(_delta('x' * 300 + str(index)), overflow=lambda transport: gaps.append(transport) or None)
        assert not gaps and fanout.contains(socket), 'a viewer one reply behind lost its subscription'
        loop.call_soon_threadsafe(socket.release.set)
        wait_until(lambda: len(socket.frames) == behind + 1, timeout=30, what='the backlog delivered')
        assert [f['params']['payload']['text'] for f in socket.frames[1:]] == [
            'x' * 300 + str(i) for i in range(1, behind + 1)]
    finally:
        loop.call_soon_threadsafe(loop.stop)
        runner.join(5)
        loop.close()



def test_fanout_to_ws_transport_serializes_once_without_json_loads(monkeypatch):
    """FanoutTransport -> WSTransport sends immutable pre-serialized JSON directly without
    json.loads round-trips, preserving FIFO order behind buffered tokens, UTF-8 byte caps,
    post-write mutation isolation, and -32603 fallback."""
    from tui_gateway import transport as transport_mod
    from tui_gateway import ws as ws_mod

    loop = asyncio.new_event_loop()
    runner = threading.Thread(target=loop.run_forever, daemon=True)
    runner.start()

    class _FakeWS:
        def __init__(self, hold_first: bool = False):
            self.scope = {"headers": []}
            self.hold_first = hold_first
            self.release = asyncio.Event()
            self.first_entered = threading.Event()
            self.sent = []
            self._calls = 0

        async def send_text(self, text: str):
            self._calls += 1
            if self.hold_first and self._calls == 1:
                self.first_entered.set()
                await self.release.wait()
            self.sent.append(text)

    loads_calls = []
    orig_loads = transport_mod.json.loads

    def spy_loads(*args, **kwargs):
        loads_calls.append(args[0])
        return orig_loads(*args, **kwargs)

    monkeypatch.setattr(transport_mod.json, "loads", spy_loads)

    fake_ws = _FakeWS(hold_first=True)
    ws_transport = ws_mod.WSTransport(fake_ws, loop, peer="test-ws")
    serialized_batches = []
    orig_write_ser = ws_transport.write_serialized_many_if_current_async

    async def spy_write_ser(lines, is_current):
        serialized_batches.append(list(lines))
        return await orig_write_ser(lines, is_current)

    ws_transport.write_serialized_many_if_current_async = spy_write_ser

    fake_ws2 = _FakeWS(hold_first=False)
    ws2 = ws_mod.WSTransport(fake_ws2, loop, peer="test-ws2")
    try:
        # 1. Mutation isolation + UTF-8 multi-byte overflow cap while first send is in flight.
        fanout = FanoutTransport(ws_transport)
        mutable = {"jsonrpc": "2.0", "method": "event", "params": {"type": "notice", "payload": {"text": "initial"}}}
        assert fanout.write(mutable) is True
        mutable["params"]["payload"]["text"] = "MUTATED_BY_CALLER"
        assert fake_ws.first_entered.wait(10), "first frame never started sending"

        gaps = []
        assert fanout.write(
            {"jsonrpc": "2.0", "method": "event", "params": {"text": "é" * (FanoutTransport._MAX_PENDING_BYTES // 2 + 10)}},
            overflow=lambda t: gaps.append(t) or None,
        ) is False
        assert len(gaps) == 1 and not fanout.contains(ws_transport)
        loop.call_soon_threadsafe(fake_ws.release.set)
        wait_until(lambda: len(fake_ws.sent) >= 1, timeout=10, what="initial frame sent")
        assert orig_loads(fake_ws.sent[0])["params"]["payload"]["text"] == "initial"
        assert len(serialized_batches) >= 1

        # 2. Buffered streaming tokens + multi-byte frame + unserializable -32603 maintain FIFO wire order.
        fanout2 = FanoutTransport(ws2)
        assert ws2.write({
            "jsonrpc": "2.0", "method": "event",
            "params": {"type": "message.delta", "session_id": "s2", "payload": {"text": "first-tok"}},
        }) is True
        assert fanout2.write({"jsonrpc": "2.0", "method": "event", "params": {"type": "notice", "payload": {"text": "café-2"}}}) is True
        assert fanout2.write({"jsonrpc": "2.0", "method": "event", "params": {"bad": object()}}) is True
        wait_until(lambda: len(fake_ws2.sent) == 3, timeout=10, what="FIFO token + fanout batch delivered")
        decoded = [orig_loads(s) for s in fake_ws2.sent]
        assert decoded[0]["params"]["payload"]["text"] == "first-tok"
        assert decoded[1]["params"]["payload"]["text"] == "café-2"
        assert decoded[2]["error"]["code"] == -32603
        assert loads_calls == [], f"json.loads called on FanoutTransport->WSTransport path: {loads_calls}"
    finally:
        ws_transport.close()
        ws2.close()
        loop.call_soon_threadsafe(loop.stop)
        runner.join(5)
        loop.close()
