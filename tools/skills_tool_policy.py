"""Skill containment and disabled-skill path disclosure policy shared by ``tools.skills_tool``
and ``tools.skills_tool_plugin``. Lower module with no dependency on the skills tool facade."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from agent import skill_utils as _skill_utils
from agent.skill_utils import (
    EXCLUDED_SKILL_DIRS,
    TIER_CREATE_DIR,
    TIER_EXTERNAL,
    TIER_LOCAL,
)
from hermes_cli import _startup_fast
from hermes_cli.config_store import ConfigLayer, ConfigStore, OnReadError
from hermes_cli.managed_scope import apply_managed_overlay
from hermes_cli.profiles import get_active_profile_name
from hermes_cli.profiles_run_elsewhere import home_runs_elsewhere
from hermes_cli.terminal_env import normalize_terminal_mapping, resolve_terminal_env
from hermes_constants import get_default_hermes_root, get_hermes_home, named_profile_home
from pm.environments import managed_immutable
from terminal_backends import hosted_scope as _hosted_scope
from terminal_backends.terminal_scope import get_terminal_scope, terminal_env
from tools.context import host_feature_enabled
from tools.skills_tool_setup import _is_remote_env_backend
from utils import env_var_enabled
from utils.path_safety import validate_within_dir

logger = logging.getLogger("tools.skills_tool")

_MANAGED_DISABLED_SKILL_PATH_PROFILES: frozenset[str] = frozenset({
    "default", "matisse", "atlas", "iris", "nuru", "vox",
})

_EXCLUDED_SKILL_DIRS_FOLDED: frozenset[str] = frozenset(d.casefold() for d in EXCLUDED_SKILL_DIRS)
_ARCHIVE_SKILL_DIRS_FOLDED: frozenset[str] = frozenset({".archive", ".curator_backups"})
_DEFAULT_PROFILE_DATA_DIRS_FOLDED: frozenset[str] = frozenset({"skills", "plugins"})


@dataclass(frozen=True)
class _ProfileContainmentContext:
    """Precomputed profile-home boundaries and managed-profile approval verdict for one scan."""

    own_homes_folded: frozenset[tuple[str, ...]]
    profiles_roots_folded: tuple[tuple[str, ...], ...]
    default_roots_folded: tuple[tuple[str, ...], ...]
    is_managed_approved: bool


def _folded_parts(path: Path) -> tuple[str, ...]:
    """Path components case-folded for cross-platform (including macOS APFS) matching."""
    return tuple(part.casefold() for part in path.parts)


def _relative_folded_parts(
    path_parts: tuple[str, ...], base_parts: tuple[str, ...],
) -> tuple[str, ...] | None:
    """Return *path_parts* relative to *base_parts* when *path_parts* is inside *base_parts*."""
    if len(path_parts) < len(base_parts) or path_parts[: len(base_parts)] != base_parts:
        return None
    return path_parts[len(base_parts) :]


def _has_excluded_skill_dir_part(parts: Iterable[str]) -> bool:
    """True if any path component matches ``EXCLUDED_SKILL_DIRS`` case-insensitively."""
    return any(part.casefold() in _EXCLUDED_SKILL_DIRS_FOLDED for part in parts)


def _has_archive_skill_dir_part(parts: Iterable[str]) -> bool:
    """True if any path component matches an archive/backup directory case-insensitively."""
    return any(part.casefold() in _ARCHIVE_SKILL_DIRS_FOLDED for part in parts)


def _owning_search_dir(skill_md: Path, all_dirs) -> Optional[Path]:
    """Most specific search dir containing *skill_md*, compared lexically: a symlinked entry
    belongs to the root that exposes it, not to the root its target lives in."""
    owners = [Path(d) for d in all_dirs if skill_md.is_relative_to(d)]
    return max(owners, key=lambda d: len(d.parts), default=None)


def _resolved_active_roots(all_dirs) -> list[Path]:
    resolved: list[Path] = []
    for d in all_dirs:
        with suppress(OSError, RuntimeError):
            resolved.append(Path(d).resolve(strict=True))
    return resolved


def _is_managed_immutable_deployment() -> bool:
    """True only on a managed-immutable release (never Desktop or unmanaged/source installs)."""
    if env_var_enabled("HERMES_DESKTOP") or env_var_enabled("HERMES_DESKTOP_MANAGED"):
        return False
    try:
        return bool(managed_immutable(Path(_startup_fast.project_root_str())))
    except Exception:
        logger.debug("Could not verify managed-immutable deployment; failing closed", exc_info=True)
        return False


def _effective_terminal_backend() -> str:
    """Resolve the active terminal backend strictly without mutating state.

    Errors from corrupt or unreadable managed/user config propagate so callers fail closed.
    Explicit ``terminal.backend`` (and legacy ``terminal.env_type``) in config overrides ambient
    ``TERMINAL_ENV`` via :func:`hermes_cli.terminal_env.resolve_terminal_env`.
    """
    if get_terminal_scope() is not None:
        return str(terminal_env("TERMINAL_ENV", "local")).strip().lower() or "local"

    managed_cfg = apply_managed_overlay({}, strict=True)
    managed_terminal = managed_cfg.get("terminal")
    if managed_terminal is not None and not isinstance(managed_terminal, Mapping):
        raise TypeError("managed terminal config must be a mapping")
    managed_norm = normalize_terminal_mapping(managed_terminal)
    managed_backend = managed_norm.get("backend")
    if isinstance(managed_backend, str) and managed_backend.strip():
        return managed_backend.strip().lower()

    effective_cfg = ConfigStore.active().read(
        ConfigLayer.EFFECTIVE,
        on_error=OnReadError.RAISE,
        readonly=True,
        backup=False,
    )
    raw_terminal = effective_cfg.get("terminal")
    if raw_terminal is not None and not isinstance(raw_terminal, Mapping):
        raise TypeError("terminal config must be a mapping")
    norm_terminal = normalize_terminal_mapping(raw_terminal)
    if isinstance(norm_terminal.get("backend"), str) and not norm_terminal["backend"].strip():
        norm_terminal.pop("backend", None)

    raw_env = os.environ.get("TERMINAL_ENV")
    base_env = {"TERMINAL_ENV": raw_env.strip()} if raw_env is not None and raw_env.strip() else {}
    resolved = resolve_terminal_env(
        raw_terminal=norm_terminal,
        default_terminal={"backend": "local"},
        base_env=base_env,
        should_override=True,
    )
    return resolved.backend.strip().lower() or "local"


def _is_local_non_hosted_backend() -> bool:
    """True only on a local, non-hosted backend (fail closed)."""
    try:
        if _hosted_scope.hosted_scope() is not None:
            return False
        if not host_feature_enabled("skills"):
            return False
        if home_runs_elsewhere(get_hermes_home()):
            return False
        backend = _effective_terminal_backend()
    except Exception:
        logger.debug("Could not verify local non-hosted backend; failing closed", exc_info=True)
        return False
    return backend == "local" and not _is_remote_env_backend(backend)


def _is_managed_approved_profile() -> bool:
    """True on a managed-immutable fleet deployment whose active profile is allowlisted."""
    if not _is_managed_immutable_deployment():
        return False
    try:
        profile = (get_active_profile_name() or "").strip()
    except Exception:
        logger.debug("Could not resolve active profile name; failing closed", exc_info=True)
        return False
    return profile in _MANAGED_DISABLED_SKILL_PATH_PROFILES


def _disabled_skill_path_disclosure_allowed() -> bool:
    """True when disabled-skill refusal responses may include the on-disk SKILL.md path."""
    return _is_local_non_hosted_backend() and _is_managed_approved_profile()


def _build_profile_boundaries(
    active_skills_dir: Path,
) -> tuple[frozenset[tuple[str, ...]], tuple[tuple[str, ...], ...], tuple[tuple[str, ...], ...]]:
    """Resolve case-folded ``(own_homes, profiles_roots, default_roots)`` once per scan."""
    own_homes: set[tuple[str, ...]] = set()
    profiles_roots: set[tuple[str, ...]] = set()
    default_roots: set[tuple[str, ...]] = set()
    for raw_home in (active_skills_dir.parent, get_hermes_home()):
        with suppress(OSError, RuntimeError):
            resolved_home = raw_home.resolve()
            own_homes.add(_folded_parts(resolved_home))
            if resolved_home.parent.name.casefold() == "profiles":
                profiles_roots.add(_folded_parts(resolved_home.parent))
                default_roots.add(_folded_parts(resolved_home.parent.parent))
            else:
                profiles_roots.add(_folded_parts(resolved_home / "profiles"))
    with suppress(OSError, RuntimeError):
        default_root = get_default_hermes_root().resolve()
        default_roots.add(_folded_parts(default_root))
        profiles_roots.add(_folded_parts(default_root / "profiles"))
    return frozenset(own_homes), tuple(sorted(profiles_roots)), tuple(sorted(default_roots))


def _build_profile_containment_context(active_skills_dir: Path) -> _ProfileContainmentContext:
    """Compute profile boundaries and managed-profile approval once for a catalog scan or lookup."""
    own_homes, profiles_roots, default_roots = _build_profile_boundaries(active_skills_dir)
    return _ProfileContainmentContext(
        own_homes_folded=own_homes,
        profiles_roots_folded=profiles_roots,
        default_roots_folded=default_roots,
        is_managed_approved=_is_managed_approved_profile(),
    )


def _is_unmounted_sibling_profile_path(
    resolved_md: Path,
    active_skills_dir: Path,
    *,
    context: _ProfileContainmentContext | None = None,
) -> bool:
    """True when *resolved_md* (already outside configured active roots) lies inside a sibling
    ``profiles/<other>`` home or an unmounted default profile's ``skills``/``plugins`` directory."""
    if context is not None:
        own_homes = context.own_homes_folded
        profiles_roots = context.profiles_roots_folded
        default_roots = context.default_roots_folded
    else:
        own_homes, profiles_roots, default_roots = _build_profile_boundaries(active_skills_dir)

    md_folded = _folded_parts(resolved_md)
    for profiles_root_parts in profiles_roots:
        rel = _relative_folded_parts(md_folded, profiles_root_parts)
        if rel and (profiles_root_parts + (rel[0],)) not in own_homes:
            return True

    for default_root_parts in default_roots:
        if default_root_parts in own_homes:
            continue
        rel = _relative_folded_parts(md_folded, default_root_parts)
        if rel and rel[0] in _DEFAULT_PROFILE_DATA_DIRS_FOLDED:
            return True

    with suppress(OSError, RuntimeError):
        named = named_profile_home(resolved_md)
        if named is not None and _folded_parts(named.resolve()) not in own_homes:
            return True
    return False


def _is_allowed_skill_candidate(
    skill_md: Path,
    search_root: Path,
    resolved_roots: list[Path],
    active_skills_dir: Path,
    *,
    resolved_md: Path | None = None,
    containment_ctx: _ProfileContainmentContext | None = None,
) -> bool:
    """Reject excluded paths (lexical and resolved, case-folded), symlinks escaping into excluded
    dirs or unmounted sibling/default profile homes, and — on approved managed-immutable fleet
    profiles — any symlink escaping outside the profile's configured active roots."""
    try:
        lexical_rel = skill_md.relative_to(search_root)
    except ValueError:
        return False
    if _has_excluded_skill_dir_part(lexical_rel.parts) or _skill_utils.is_excluded_skill_path(
        lexical_rel, root=search_root,
    ):
        return False
    if resolved_md is None:
        try:
            resolved_md = skill_md.resolve(strict=True)
        except (OSError, RuntimeError):
            return False
    if _has_archive_skill_dir_part(resolved_md.parts):
        return False
    resolved_owner = _owning_search_dir(resolved_md, resolved_roots)
    if resolved_owner is not None:
        try:
            resolved_rel = resolved_md.relative_to(resolved_owner)
        except ValueError:
            return False
        if _has_excluded_skill_dir_part(resolved_rel.parts):
            return False
        return not _skill_utils.is_excluded_skill_path(resolved_rel, root=resolved_owner)
    if _has_excluded_skill_dir_part(resolved_md.parts):
        return False
    if _is_unmounted_sibling_profile_path(resolved_md, active_skills_dir, context=containment_ctx):
        return False
    is_managed_approved = (
        containment_ctx.is_managed_approved
        if containment_ctx is not None
        else _is_managed_approved_profile()
    )
    if is_managed_approved:
        return False
    return True


def _should_disclose_disabled_skill_path(
    skill_md: Path, roots: list[tuple[int, Path]], active_skills_dir: Path,
) -> bool:
    """True only when a disabled local/create_dir/external skill may disclose its exact on-disk
    SKILL.md path: local non-hosted backend, managed-immutable approved fleet profile, and both
    lexical and resolved SKILL.md strictly inside allowed roots (excluding TIER_PROJECT,
    EXCLUDED_SKILL_DIRS, and unmounted sibling/default profile homes)."""
    if not _disabled_skill_path_disclosure_allowed():
        return False
    allowed_tiers = (TIER_LOCAL, TIER_CREATE_DIR, TIER_EXTERNAL)
    all_dirs = [d for _t, d in roots]
    tier_of = {d: t for t, d in roots}
    owner = _owning_search_dir(skill_md, all_dirs)
    if owner is None or tier_of.get(owner) not in allowed_tiers:
        return False
    try:
        lexical_rel = skill_md.relative_to(owner)
    except ValueError:
        return False
    if _has_excluded_skill_dir_part(lexical_rel.parts) or _skill_utils.is_excluded_skill_path(
        lexical_rel, root=owner,
    ):
        return False
    try:
        resolved_md = skill_md.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    if _has_archive_skill_dir_part(resolved_md.parts):
        return False
    allowed_dirs = [d for tier, d in roots if tier in allowed_tiers]
    resolved_allowed = _resolved_active_roots(allowed_dirs)
    resolved_owner = _owning_search_dir(resolved_md, resolved_allowed)
    if resolved_owner is None:
        return False
    try:
        resolved_rel = resolved_md.relative_to(resolved_owner)
    except ValueError:
        return False
    if _has_excluded_skill_dir_part(resolved_rel.parts):
        return False
    return not _skill_utils.is_excluded_skill_path(resolved_rel, root=resolved_owner)


def _is_allowed_linked_file(
    skill_root: Path,
    target: Path,
    *,
    resolved_root: Path | None = None,
) -> bool:
    """True when *target* resolves within *skill_root* and neither its lexical nor resolved
    relative path enters an excluded or archive directory."""
    try:
        root_resolved = resolved_root if resolved_root is not None else skill_root.resolve(strict=True)
        target_resolved = target.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return False
    if validate_within_dir(target_resolved, root_resolved) is not None:
        return False
    abs_root = Path(os.path.abspath(skill_root))
    abs_target = Path(os.path.abspath(target))
    lexical_rel: Path | None = None
    for candidate_root in (abs_root, root_resolved):
        with suppress(ValueError):
            lexical_rel = abs_target.relative_to(candidate_root)
            break
    if lexical_rel is None:
        return False
    try:
        resolved_rel = target_resolved.relative_to(root_resolved)
    except ValueError:
        return False
    return not (
        _has_excluded_skill_dir_part(lexical_rel.parts)
        or _has_archive_skill_dir_part(lexical_rel.parts)
        or _has_excluded_skill_dir_part(resolved_rel.parts)
        or _has_archive_skill_dir_part(resolved_rel.parts)
        or _has_archive_skill_dir_part(target_resolved.parts)
    )
