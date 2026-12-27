"""``compression.summary_input_max_chars`` reaches ``/compress`` and rebuilds a cached agent."""

from types import SimpleNamespace

import pytest

from agent.context_compressor import ContextCompressor
from gateway.run import GatewayRunner
from gateway.session_authority import SessionAuthority
from gateway.session_controls import AuthorityConnection
from gateway.session_local import create_local_session
from tests.fixtures.storage_read import session_row
from tests.fixtures.storage_seed import seed_messages
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


def test_changing_the_cap_rebuilds_the_cached_agent():
    signature = GatewayRunner._extract_cache_busting_config
    assert signature({"compression": {"summary_input_max_chars": 600_000}}) != signature({})


@pytest.mark.asyncio
async def test_manual_compress_reads_up_to_the_configured_cap(tmp_path, monkeypatch):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore

    monkeypatch.setattr(run, "_load_gateway_config", lambda *_a: {"compression": {"summary_input_max_chars": 600_000}})
    caps = []
    monkeypatch.setattr(ContextCompressor, "compress",
                        lambda self, messages, **_kw: caps.append(self.summary_input_max_chars) or messages)
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    db = store.persistence
    runner = SimpleNamespace(session_store=store, _session_db=db, adapters={}, _draining=False,
                             _evict_cached_agent=lambda route: None,
                             _resolve_session_agent_runtime=lambda **k: ("frozen", {}))
    authority = SessionAuthority(runner, profile_id=str(tmp_path), instance_id="owner",
                                 persistence=storage_handle(db.scope.profile_dir),
                                 epoch=db.runtime.begin_epoch(instance_id="owner"))
    owner = AuthorityConnection(authority, object(), {"user_id": "human"})
    ref = create_local_session(authority, owner.actor, dict(
        request_id="cap", source="cli", cwd=str(tmp_path), model="frozen", toolsets=[]))
    for i in range(4):
        seed_messages(db, ref.session_id, {"role": "user", "content": f"question {i}"})
        seed_messages(db, ref.session_id, {"role": "assistant", "content": f"answer {i}"})
    row = session_row(db, ref.session_id)
    try:
        reply = await owner.dispatch({"id": 1, "method": "session.mutate", "params": {
            "session_id": ref.session_id, "request_id": "compress", "operation": "compress", "payload": {},
            "expected_revision": row["runtime_revision"], "expected_generation": row["runtime_generation"]}})
        assert reply.get("result", {}).get("status") == "noop", reply
        assert caps == [600_000]
    finally:
        await owner.close()
