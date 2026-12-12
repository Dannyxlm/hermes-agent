"""Record the per-call projection within the same transaction as the token delta."""

import time

from agent.api_value_pricing import estimate_aggregate_api_value_decimal
from agent.usage_pricing import CanonicalUsage
from session_rules.usage import USAGE_COUNTERS as _COUNTERS, resolve_usage_chat


def _chat_id(conn, session_id):
    def read_parent(sid):
        return conn.execute("SELECT s.parent_session_id, s.source, s.model_config, p.end_reason "
                           "FROM sessions s LEFT JOIN sessions p ON p.id=s.parent_session_id WHERE s.id=?",
                           (sid,)).fetchone()

    return resolve_usage_chat(session_id, read_parent)


def record_usage_event(conn, session_id, *, model, provider, counts, task="", turn_id=None, occurred_at=None):
    counters = {key: int(counts.get(key) or 0) for key in _COUNTERS}
    usage = CanonicalUsage(
        input_tokens=counters["input_tokens"],
        output_tokens=counters["output_tokens"],
        cache_read_tokens=counters["cache_read_tokens"],
        cache_write_tokens=counters["cache_write_tokens"],
        reasoning_tokens=counters["reasoning_tokens"],
    )
    value = estimate_aggregate_api_value_decimal(model, usage, provider=provider,
                                                api_call_count=counters["api_call_count"])
    exact = value["estimated_cost_usd"]
    conn.execute("""INSERT INTO usage_events (
        session_id, chat_id, occurred_at, turn_id, model, provider, task,
        input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens, api_call_count,
        estimated_cost_usd, price_reason, pricing_date, source_url)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (session_id, _chat_id(conn, session_id), time.time() if occurred_at is None else occurred_at,
         turn_id or None, model, provider, task, *counters.values(),
         float(exact) if exact is not None else None, value["reason"], value["pricing_date"], value["source_url"]))
