"""Credential rotation recovery for live agent sessions."""

import contextlib
import logging

logger = logging.getLogger("agent.agent_runtime_helpers")


def _revert_credential_rotation(agent) -> None:
    """Move a live session back onto the credential a quota bench rotated it off, once the bench
    lifts. New sessions already do this through ``select()``; without it a long-lived (gateway)
    session keeps billing the fallback for its whole life (#114501). Credential-only: the
    model/base_url/compressor restore stays gated on ``_fallback_activated``."""
    revert_id = getattr(agent, "_credential_pool_revert_id", None)
    if not revert_id:
        return
    pool = getattr(agent, "_credential_pool", None)
    if pool is None or getattr(agent, "_credential_pool_entry_id", None) == revert_id:
        agent._credential_pool_revert_id = None
        return
    try:
        entry = pool.reclaim(revert_id, model=getattr(agent, "model", None))
    except Exception as exc:
        logger.warning("Credential revert check failed: %s", exc)
        return
    if entry is None:
        if not any(getattr(e, "id", None) == revert_id for e in pool.entries()):
            agent._credential_pool_revert_id = None  # removed meanwhile: there is nothing to go back to
        return  # still cooling down; check again next turn
    prior_entry_id = getattr(agent, "_credential_pool_entry_id", None)
    if agent._swap_credential(entry) is not False:
        logger.info(
            "Credential %s (%s) available again — reverted pool rotation",
            getattr(entry, "id", "?"), getattr(entry, "label", "?"),
        )
        with contextlib.suppress(Exception):
            from agent.serving_events import account_label, emit_account_switched, reset_serving_dedupe
            reset_serving_dedupe(agent)
            emit_account_switched(
                agent, from_account=account_label(agent, prior_entry_id),
                to_account=account_label(agent, getattr(entry, "id", None)), cause="revert",
            )
    agent._credential_pool_revert_id = None
