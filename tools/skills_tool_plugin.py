"""Plugin-provided skill serving for ``skill_view`` (``plugin:skill`` names) plus the JSON /
file-serving helpers shared with the local-skill path."""

import importlib.util
import json
import logging
import os
from contextlib import suppress
from pathlib import Path
from typing import Any

from agent.skill_utils import (
    get_disabled_skill_names,
    is_excluded_skill_path,
    parse_frontmatter,
    skill_matches_platform,
)
from hermes_cli.plugins_manifest import resolve_module_origin
from hermes_constants import get_hermes_home
from plugins import memory as _memory_plugins
from tools.skills_tool_policy import (
    _EXCLUDED_SKILL_DIRS_FOLDED,
    _disabled_skill_path_disclosure_allowed,
    _has_archive_skill_dir_part,
    _has_excluded_skill_dir_part,
    _is_allowed_linked_file,
    _is_managed_immutable_deployment,
    _is_unmounted_sibling_profile_path,
)
from tools.skills_tool_setup import SkillReadinessStatus
from utils.path_safety import validate_within_dir

logger = logging.getLogger("tools.skills_tool")

MAX_NAME_LENGTH = 64  # Anthropic-recommended progressive-disclosure limits
MAX_DESCRIPTION_LENGTH = 1024
_INJECTION_PATTERNS: list = [  # shared by local-skill and plugin-skill paths
    "ignore previous instructions", "ignore all previous", "you are now",
    "disregard your", "forget your instructions", "new instructions:",
    "system prompt:", "<system>", "]]>"]
_SUPPORT_DIRS = ("references", "templates", "assets", "scripts")
_SKILL_FILE_EXTS = {".md", ".py", ".yaml", ".yml", ".json", ".tex", ".sh"}


def _json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _fail(error: str, **extra) -> str:
    return _json({"success": False, "error": error, **extra})


def _read_skill_text(path: Path) -> str:
    """utf-8-sig + errors="replace": user-authored SKILL.md may carry a Notepad BOM or stray
    bytes; pinning UTF-8 keeps skill_view deterministic across host locales."""
    return path.read_text(encoding="utf-8-sig", errors="replace")


def _truncate_description(description: str) -> str:
    if len(description) <= MAX_DESCRIPTION_LENGTH:
        return description
    return description[: MAX_DESCRIPTION_LENGTH - 3] + "..."


def _safe_frontmatter(
    path: Path | None = None, *, content: str | None = None, parse_fn=None,
) -> dict[str, Any]:
    """Frontmatter of *path* (or of *content*), ``{}`` on any read/parse failure.

    A *path* parse is memoized on the file's stat identity: ``skill_view`` resolves a name by
    checking the frontmatter of every SKILL.md (~440 here), and re-parsing them all in pure
    Python on each call made batched skill loads queue on the GIL (p50 3.4 s, p90 13 s).
    The returned dict is a shallow copy: callers must not mutate nested values."""
    parser = parse_fn or parse_frontmatter
    if content is None and path is not None:
        with suppress(OSError):
            st = os.stat(path)
            key = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size, parser)
            hit = _FRONTMATTER_MEMO.get(str(path))
            if hit is not None and hit[0] == key:
                return dict(hit[1])
            parsed = {}
            with suppress(Exception):
                parsed = parser(_read_skill_text(path))[0]
            _FRONTMATTER_MEMO[str(path)] = (key, parsed)
            return dict(parsed)
    with suppress(Exception):
        text = content if content is not None else (_read_skill_text(path) if path is not None else None)
        if text is None:
            return {}
        return parser(text)[0]
    return {}


_FRONTMATTER_MEMO: dict[str, tuple[tuple, dict[str, Any]]] = {}


def _available_skill_files(skill_dir: Path) -> dict[str, list[str]]:
    """Non-SKILL.md files grouped by support dir (+ "other" for known source extensions
    elsewhere); empty groups and excluded/escaping paths dropped."""
    try:
        resolved_root = skill_dir.resolve(strict=True)
    except (OSError, RuntimeError):
        return {}
    groups: dict[str, list[str]] = {}
    for f in skill_dir.rglob("*"):
        if not f.is_file() or f.name == "SKILL.md":
            continue
        if not _is_allowed_linked_file(skill_dir, f, resolved_root=resolved_root):
            continue
        rel = f.relative_to(skill_dir).as_posix()
        top = rel.split("/", 1)[0] if "/" in rel else None
        if top in _SUPPORT_DIRS or f.suffix in _SKILL_FILE_EXTS:
            groups.setdefault(top if top in _SUPPORT_DIRS else "other", []).append(rel)
    return {k: groups[k] for k in (*_SUPPORT_DIRS, "other") if k in groups}


class _LinkedFileResult(str):
    """Carry the source to the repeat-view check without exposing it in the JSON."""

    source: tuple[Path, Path, str | None]


def _linked_file_in_excluded_dir(skill_root: Path, target: Path, source: Path, resolved_root: Path) -> bool:
    """True if *target* or *source* enters an excluded or archive directory inside *skill_root*."""
    abs_root = Path(os.path.abspath(skill_root))
    abs_target = Path(os.path.abspath(target))
    lexical_rel: Path | None = None
    for candidate_root in (abs_root, resolved_root):
        with suppress(ValueError):
            lexical_rel = abs_target.relative_to(candidate_root)
            break
    if lexical_rel is None:
        return True
    try:
        resolved_rel = source.relative_to(resolved_root)
    except ValueError:
        return True
    return (
        _has_excluded_skill_dir_part(lexical_rel.parts)
        or _has_archive_skill_dir_part(lexical_rel.parts)
        or _has_excluded_skill_dir_part(resolved_rel.parts)
        or _has_archive_skill_dir_part(resolved_rel.parts)
        or _has_archive_skill_dir_part(source.parts)
    )


def _serve_skill_file(
    skill_root: Path, file_path: str, label: str, *, hint: str | None = None,
    list_available: bool = False, read_error_prefix: bool = False, mark_read: bool = False, plugin: str | None = None) -> str:
    """Serve one linked file from a skill directory as a skill_view JSON result. ``hint``
    decorates traversal/containment errors; ``list_available`` adds the available-files listing
    on not-found (local); ``read_error_prefix`` wraps non-decode read errors (plugin) instead
    of propagating to the caller's handler."""
    from utils.path_safety import has_traversal_component, validate_within_dir
    extra = {"hint": hint} if hint else {}
    if has_traversal_component(file_path):
        return _fail("Path traversal ('..') is not allowed.", **extra)
    target = skill_root / file_path
    try:
        resolved_root = skill_root.resolve()
        source = target.resolve()
    except (OSError, ValueError) as exc:
        return _fail(f"Path escapes allowed directory: {exc}", **extra)
    if path_error := validate_within_dir(source, skill_root):
        return _fail(path_error, **extra)
    if _linked_file_in_excluded_dir(skill_root, target, source, resolved_root):
        return _fail("Access to excluded directory is not allowed.", **extra)
    # is_file(), not exists(): a bare directory must take the not-found branch.
    if not source.is_file():
        listing = {} if not list_available else {
            "available_files": _available_skill_files(skill_root),
            "hint": "Use one of the available file paths listed above"}
        return _fail(f"File '{file_path}' not found in skill '{label}'.", **listing)
    try:
        content = _read_skill_text(source)
    except UnicodeDecodeError:
        result = _LinkedFileResult(_json({
            "success": True, "name": label, "file": file_path, "is_binary": True,
            "content": f"[Binary file: {target.name}, size: {source.stat().st_size} bytes]"}))
        result.source = (skill_root, source, plugin)
        return result
    except Exception as exc:
        if not read_error_prefix:
            raise
        return _fail(f"Failed to read '{file_path}': {exc}")
    if mark_read:
        _mark_background_review_read(target)
    result = _LinkedFileResult(_json({
        "success": True, "name": label, "file": file_path, "content": content,
        "file_type": target.suffix}))
    result.source = (skill_root, source, plugin)
    return result


def _mark_background_review_read(path: Path) -> None:
    try:
        from tools.skill_manager_guards import mark_background_review_skill_read
        mark_background_review_skill_read(path)
    except Exception:
        logger.debug("Could not record background-review skill read for %s", path, exc_info=True)


def _preprocess_skill(content: str, skill_dir, session_id, debug_msg: str, *args) -> str:
    """Apply the configured SKILL.md preprocessing; on failure log and serve raw."""
    try:
        from agent.skill_preprocessing import preprocess_skill_content
        return preprocess_skill_content(content, skill_dir, session_id=session_id)
    except Exception:
        logger.debug(debug_msg, *args, exc_info=True)
        return content


def _is_valid_package_root_dir(candidate: Path) -> bool:
    """True when *candidate* is a real directory that is not an excluded container such as site-packages."""
    return candidate.is_dir() and candidate.name.casefold() not in _EXCLUDED_SKILL_DIRS_FOLDED


def _origin_to_source_path(origin: str) -> Path:
    if origin.endswith((".pyc", ".pyo")):
        with suppress(Exception):
            origin = importlib.util.source_from_cache(origin)
    return Path(origin)


def _package_root_from_dotted_file(file_path: Path, parts: list[str]) -> Path | None:
    """Walk from a submodule file back to its top-level package directory, verifying the name."""
    up = len(parts) - 1 if file_path.name == "__init__.py" else len(parts) - 2
    if not (0 <= up < len(file_path.parents)):
        return None
    pkg_root = file_path.parents[up]
    if pkg_root.name.casefold() == parts[0].casefold() and _is_valid_package_root_dir(pkg_root):
        return pkg_root
    return None


def _namespace_subpackage_root(top_pkg: str, subparts: list[str]) -> Path | None:
    """For a PEP 420 namespace package, bind to the first concrete subpackage (with ``__init__.py``)
    along *subparts* rather than widening to the shared namespace directory or site-packages."""
    spec = importlib.util.find_spec(top_pkg)
    if spec is None or spec.origin is not None or not spec.submodule_search_locations:
        return None
    search_paths = [Path(p) for p in spec.submodule_search_locations]
    for sub in subparts:
        next_paths: list[Path] = []
        for base in search_paths:
            pkg_init = base / sub / "__init__.py"
            if pkg_init.is_file() and _is_valid_package_root_dir(pkg_init.parent):
                return pkg_init.parent
            if (base / sub).is_dir():
                next_paths.append(base / sub)
        search_paths = next_paths
    return None


def _resolve_entrypoint_from_spec(mod_name: str, parts: list[str]) -> Path | None:
    """Resolve an entry-point plugin's package directory without importing it."""
    top_pkg = parts[0]
    with suppress(Exception):
        if top_origin := resolve_module_origin(top_pkg):
            top_path = _origin_to_source_path(top_origin)
            if top_path.name == "__init__.py" and _is_valid_package_root_dir(top_path.parent):
                return top_path.parent
            # Bare single-file module directly in site-packages has no dedicated package root.
            return None
    with suppress(Exception):
        if ns_root := _namespace_subpackage_root(top_pkg, parts[1:]):
            return ns_root
    if len(parts) > 1:
        with suppress(Exception):
            if full_origin := resolve_module_origin(mod_name):
                return _package_root_from_dotted_file(_origin_to_source_path(full_origin), parts)
    return None


def _resolve_entrypoint_package_root(manifest, module) -> Path | None:
    """Resolve the owning package directory of an entry-point plugin without ever returning
    ``site-packages`` (or another excluded container). Works for both in-process submodule
    entrypoints and host-isolated entrypoints where ``loaded.module`` is ``None``."""
    raw_ep = (getattr(manifest, "path", None) or "").partition(":")[0].strip()
    mod_name = raw_ep or (getattr(module, "__name__", None) or "").strip()
    parts = [p for p in mod_name.split(".") if p]

    if parts:
        if resolved := _resolve_entrypoint_from_spec(mod_name, parts):
            return resolved

    module_file = getattr(module, "__file__", None)
    if not module_file:
        return None
    mf = _origin_to_source_path(str(module_file))
    if len(parts) > 1:
        return _package_root_from_dotted_file(mf, parts)
    if mf.name == "__init__.py":
        return mf.parent if _is_valid_package_root_dir(mf.parent) else None
    if _is_valid_package_root_dir(mf.parent) and (not parts or mf.parent.name.casefold() == parts[0].casefold()):
        return mf.parent
    return None


def _owning_plugin_root(pm, qualified_name: str, namespace: str, skill_md: Path) -> tuple[Path | None, bool]:
    """Return ``(plugin_root, has_loaded_owner)`` for *qualified_name*."""
    del skill_md
    entry = pm._plugin_skills.get(qualified_name) or {}
    owner_keys = [
        v for v in (entry.get("plugin_key"), entry.get("plugin_name"), entry.get("plugin"), namespace)
        if isinstance(v, str) and v
    ]
    loaded = None
    for key in owner_keys:
        if (cand := pm._plugins.get(key)) is not None:
            loaded = cand
            break
    if loaded is None and owner_keys:
        owner_set = set(owner_keys)
        for cand in pm._plugins.values():
            manifest = getattr(cand, "manifest", None)
            if manifest is None:
                continue
            if manifest.name in owner_set or (manifest.key and manifest.key in owner_set):
                loaded = cand
                break
    if loaded is not None:
        manifest = getattr(loaded, "manifest", None)
        if manifest is not None and manifest.path and manifest.source != "entrypoint":
            return Path(manifest.path), True
        return _resolve_entrypoint_package_root(manifest, getattr(loaded, "module", None)), True
    try:
        active_provider = _memory_plugins._get_active_memory_provider()
    except Exception:
        logger.debug("Could not query active memory provider", exc_info=True)
        active_provider = None
    if active_provider and namespace == active_provider:
        try:
            provider_dir = _memory_plugins.find_provider_dir(namespace)
        except Exception:
            logger.debug("Could not resolve memory provider dir for %s", namespace, exc_info=True)
            provider_dir = None
        return provider_dir, True
    return None, False


def _validate_plugin_skill_path(
    pm, qualified_name: str, namespace: str, skill_md: Path, *, active_skills_dir: Path | None = None,
) -> tuple[bool, bool]:
    """Validate lexical + resolved containment of a plugin skill against its owning plugin root
    and excluded skill directories. Returns ``(allowed, strict_owned_root)``."""
    try:
        resolved_md = skill_md.resolve(strict=True)
    except (OSError, RuntimeError):
        return False, False
    if _has_archive_skill_dir_part((*skill_md.parts, *resolved_md.parts)):
        return False, False

    plugin_root, has_loaded_owner = _owning_plugin_root(pm, qualified_name, namespace, skill_md)
    if plugin_root is not None:
        try:
            resolved_root = plugin_root.resolve(strict=True)
        except (OSError, RuntimeError):
            return False, False
        abs_md = Path(os.path.abspath(skill_md))
        abs_root = Path(os.path.abspath(plugin_root))
        lexical_rel: Path | None = None
        for candidate_root in (abs_root, resolved_root):
            with suppress(ValueError):
                lexical_rel = abs_md.relative_to(candidate_root)
                break
        if lexical_rel is None:
            return False, False
        if (_has_excluded_skill_dir_part(lexical_rel.parts)
                or is_excluded_skill_path(lexical_rel, root=plugin_root)):
            return False, False
        try:
            resolved_rel = resolved_md.relative_to(resolved_root)
        except ValueError:
            return False, False
        if (_has_excluded_skill_dir_part(resolved_rel.parts)
                or is_excluded_skill_path(resolved_rel, root=resolved_root)):
            return False, False
        return True, True

    if has_loaded_owner or _is_managed_immutable_deployment():
        return False, False

    if (_has_excluded_skill_dir_part((*skill_md.parts, *resolved_md.parts))
            or is_excluded_skill_path(skill_md)):
        return False, False
    if validate_within_dir(skill_md, skill_md.parent) is not None:
        return False, False
    skills_dir = active_skills_dir if active_skills_dir is not None else (get_hermes_home() / "skills")
    if _is_unmounted_sibling_profile_path(resolved_md, skills_dir):
        return False, False
    return True, False


def _default_is_skill_disabled(*names: str) -> bool:
    return bool(set(names) & get_disabled_skill_names())


def _serve_plugin_skill(
    skill_md: Path, namespace: str, bare: str, file_path: str | None = None, *,
    preprocess: bool = True, session_id: str | None = None,
    active_skills_dir: Path | None = None, is_disabled_fn=None,
    platform_match_fn=None, parse_frontmatter_fn=None) -> str:
    """Read a plugin-provided skill, apply guards, return JSON."""
    from hermes_cli.plugins import _get_disabled_plugins, get_plugin_manager
    from hermes_cli.plugins_content import plugin_skill_owners
    qualified_name = f"{namespace}:{bare}"
    pm = get_plugin_manager()
    if disabled := sorted(plugin_skill_owners(pm, qualified_name) & _get_disabled_plugins()):
        return _fail(f"Plugin '{disabled[0]}' is disabled. Re-enable with: hermes plugins enable {disabled[0]}")
    allowed, strict_owned_root = _validate_plugin_skill_path(
        pm, qualified_name, namespace, skill_md, active_skills_dir=active_skills_dir,
    )
    if not allowed:
        return _fail(f"Skill '{qualified_name}' is outside its plugin root or in an excluded directory.")
    try:
        content = _read_skill_text(skill_md)
    except Exception as e:
        return _fail(f"Failed to read skill '{qualified_name}': {e}")
    parsed_frontmatter = _safe_frontmatter(content=content, parse_fn=parse_frontmatter_fn)
    disabled_check = is_disabled_fn or _default_is_skill_disabled
    if disabled_check(qualified_name):
        extra = (
            {"path": str(skill_md)}
            if strict_owned_root and _disabled_skill_path_disclosure_allowed()
            else {}
        )
        return _fail(f"Skill '{qualified_name}' is disabled.", **extra)
    platform_check = platform_match_fn or skill_matches_platform
    if not platform_check(parsed_frontmatter):
        return _fail(f"Skill '{qualified_name}' is not supported on this platform.",
                     readiness_status=SkillReadinessStatus.UNSUPPORTED.value)
    if file_path:
        return _serve_skill_file(skill_md.parent, file_path, qualified_name, read_error_prefix=True, plugin=qualified_name)
    if any(p in content.lower() for p in _INJECTION_PATTERNS):
        logger.warning(
            "Plugin skill '%s:%s' contains patterns that may indicate prompt injection", namespace, bare)
    banner = ""
    with suppress(Exception):  # bundle-context banner: sibling skills of the same plugin
        siblings = [s for s in get_plugin_manager().list_plugin_skills(namespace) if s != bare]
        banner = f"[Bundle context: This skill is part of the '{namespace}' plugin." + (
            f"\nSibling skills: {', '.join(siblings)}.\nUse qualified form to invoke siblings "
            f"(e.g. {namespace}:{siblings[0]})." if siblings else "") + "]\n\n"
    rendered_content = content if not preprocess else _preprocess_skill(
        content, skill_md.parent, session_id, "Could not preprocess plugin skill %s:%s",
        namespace, bare)
    return _json({
        "success": True, "name": qualified_name, "content": banner + rendered_content,
        "description": _truncate_description(str(parsed_frontmatter.get("description", ""))),
        "linked_files": _plugin_skill_linked_files(skill_md.parent),
        "readiness_status": SkillReadinessStatus.AVAILABLE.value,
        "skill_dir": str(skill_md.parent)})


def _plugin_skill_linked_files(skill_root: Path) -> dict[str, list[str]] | None:
    try:
        resolved_root = skill_root.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    linked: dict[str, list[str]] = {}
    for category in _SUPPORT_DIRS:
        files = [
            str(path.relative_to(skill_root)) for path in sorted((skill_root / category).rglob("*"))
            if path.is_file() and _is_allowed_linked_file(skill_root, path, resolved_root=resolved_root)]
        if files:
            linked[category] = files
    return linked or None
