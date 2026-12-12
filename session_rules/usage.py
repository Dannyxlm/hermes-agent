"""Usage event counters and chat attribution shared by writes and historical reads."""

import json

USAGE_COUNTERS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens", "api_call_count")


def follows_usage_parent(source, model_config, parent_end_reason):
    delegated = source in {"subagent", "delegate"}
    if model_config:
        try:
            config = json.loads(model_config)
            if isinstance(config, dict) and config.get("_branched_from"):
                return False
            delegated = delegated or isinstance(config, dict) and bool(config.get("_delegate_from"))
        except (ValueError, TypeError):
            pass
    return parent_end_reason == "compression" or delegated


def resolve_usage_chat(session_id, read_parent):
    """Compression and delegated work belong to the owning chat; explicit branches do not."""
    seen = set()
    while session_id not in seen:
        seen.add(session_id)
        row = read_parent(session_id)
        if not row or not row[0]:
            break
        if not follows_usage_parent(row[1], row[2], row[3]):
            break
        session_id = row[0]
    return session_id
