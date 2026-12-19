"""Route-aware auxiliary ``extra_body`` construction and cross-provider projection.

Extracted from ``agent/auxiliary_client.py`` to keep route-pinned keys (such as ``service_tier``)
from leaking onto cross-provider destinations during pre-request reroutes, fallback retries, and
credential-refreshed rebuilds while preserving valid tier controls on same-provider fallbacks.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, Optional

PRIMARY_ROUTE_EXTRA_BODY_KEYS: frozenset[str] = frozenset({"service_tier"})

_FALLBACK_LABEL_RE = re.compile(r"(?:fallback_chain\[\d+\]|fallback_providers\[\d+\]|main-agent)\(([^)]+)\)$")


def _default_normalize_provider(provider: Optional[str]) -> str:
    raw = str(provider or "").strip()
    match = _FALLBACK_LABEL_RE.match(raw)
    if match:
        raw = match.group(1).strip()
    norm = raw.lower()
    if norm.startswith("custom:"):
        norm = norm.split(":", 1)[1].strip() or "custom"
    return "openai-codex" if norm == "codex" else norm


def project_extra_body_for_destination(
    extra_body: Optional[dict[str, Any]],
    *,
    primary_provider: Optional[str],
    destination_provider: Optional[str],
    destination_extra_body: Optional[dict[str, Any]] = None,
    normalize_provider: Optional[Callable[[Optional[str]], str]] = None,
) -> dict[str, Any]:
    """Project *extra_body* onto *destination_provider* after final destination selection.

    Primary-route keys (``service_tier``) are stripped whenever ``destination_provider`` differs
    from an explicit ``primary_provider``. Same-provider fallbacks retain valid tier controls.
    An explicit ``destination_extra_body`` (e.g., on a configured fallback entry) is overlaid last.
    """
    projected = dict(extra_body) if isinstance(extra_body, dict) else {}
    norm_fn = normalize_provider or _default_normalize_provider
    primary_norm = norm_fn(primary_provider)
    destination_norm = norm_fn(destination_provider)
    if (
        primary_norm
        and primary_norm != "auto"
        and destination_norm
        and destination_norm != "auto"
        and destination_norm != primary_norm
    ):
        for key in PRIMARY_ROUTE_EXTRA_BODY_KEYS:
            projected.pop(key, None)
    if isinstance(destination_extra_body, dict) and destination_extra_body:
        projected.update(destination_extra_body)
    return projected


def build_task_extra_body(
    task: Optional[str],
    task_config: dict[str, Any],
    *,
    log: Optional[logging.Logger] = None,
) -> dict[str, Any]:
    """Shallow copy of ``auxiliary.<task>.extra_body`` with ``reasoning_effort`` folded into
    ``reasoning`` unless one is configured (more specific wins). MoA tasks are excluded."""
    raw = task_config.get("extra_body")
    result = dict(raw) if isinstance(raw, dict) else {}
    if "reasoning" in result:
        return result
    effort = task_config.get("reasoning_effort")
    if effort is None or effort == "":
        return result
    target_log = log or logging.getLogger(__name__)
    if task in ("moa_reference", "moa_aggregator"):
        target_log.warning(
            "auxiliary.%s.reasoning_effort is not supported — MoA reasoning depth is per-slot: set reasoning_effort "
            "on the preset's reference_models entries / aggregator instead (moa.presets.<name>...). Ignoring.",
            task,
        )
        return result
    from hermes_constants import parse_reasoning_effort
    parsed = parse_reasoning_effort(effort)
    if parsed is not None:
        result["reasoning"] = parsed
    else:
        target_log.warning(
            "auxiliary.%s.reasoning_effort %r is not a valid level (none, minimal, low, medium, high, xhigh, max, ultra) — ignoring",
            task, effort,
        )
    return result
