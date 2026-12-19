"""Tests for nested category plugin detection and bounded secondary plugin recovery (PR0D / U17)."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway.run_fast_boot import recover_secondary_plugins_bounded
from hermes_cli.left_core_migration.homes import _tree_lists, plugin_present, plugin_tree_dir
from tests.waiting import async_wait_until


def test_plugin_present_detects_nested_model_provider_google(tmp_path):
    """Profile with plugins/model-providers/google/ is recognized without re-installing."""
    vox_home = tmp_path / "vox"
    google_dir = vox_home / "plugins" / "model-providers" / "google"
    google_dir.mkdir(parents=True)
    (google_dir / "plugin.yaml").write_text("name: google\nversion: 1.0.0\n", encoding="utf-8")
    (google_dir / "__init__.py").write_text("", encoding="utf-8")

    assert plugin_present("google", vox_home) is True
    assert plugin_tree_dir("google", vox_home) == google_dir


@pytest.mark.parametrize(
    ("rel_path", "plugin", "marker"),
    [
        ("platforms/feishu", "feishu", "plugin.yaml"),
        ("observability/langfuse", "langfuse", "plugin.yaml"),
        ("dashboard-auth/custom-sso", "custom-sso", "plugin.yaml"),
        ("custom-category/my-plugin", "my-plugin", "__init__.py"),
        ("custom-category/portable-plug", "portable-plug", "plugin.json"),
    ],
)
def test_plugin_present_detects_nested_categories_and_manifests(tmp_path, rel_path, plugin, marker):
    home = tmp_path / "home"
    target = home / "plugins" / rel_path
    target.mkdir(parents=True)
    (target / marker).write_text("{}" if marker.endswith(".json") else "name: x\n", encoding="utf-8")

    assert plugin_present(plugin, home) is True
    assert plugin_tree_dir(plugin, home) == target


def test_plugin_present_ignores_staging_flat_children_and_plain_folders(tmp_path):
    home = tmp_path / "home"
    # Transient staging dir must never count as installed.
    (home / "plugins" / ".install-google" / "google").mkdir(parents=True)
    (home / "plugins" / ".install-google" / "google" / "plugin.yaml").write_text("name: google\n", encoding="utf-8")
    # Dunder dir must never count as a category.
    (home / "plugins" / "__pycache__" / "google").mkdir(parents=True)
    # A flat plugin root containing a subfolder named "google" is not a category dir.
    flat = home / "plugins" / "other-plugin"
    (flat / "google").mkdir(parents=True)
    (flat / "plugin.yaml").write_text("name: other-plugin\n", encoding="utf-8")
    (flat / "google" / "__init__.py").write_text("", encoding="utf-8")
    # An unknown non-plugin directory without a manifest or __init__.py must not match.
    (home / "plugins" / "notes" / "google").mkdir(parents=True)

    assert plugin_present("google", home) is False
    assert plugin_tree_dir("google", home) is None


def test_tree_lists_resolves_nested_google_plugin_disabled(tmp_path):
    home = tmp_path / "vox"
    google_dir = home / "plugins" / "model-providers" / "google"
    google_dir.mkdir(parents=True)
    (google_dir / "plugin.yaml").write_text("name: google\n", encoding="utf-8")
    (home / "config.yaml").write_text(
        "plugins:\n  disabled:\n    - model-providers/google\n",
        encoding="utf-8",
    )

    enabled, disabled = _tree_lists(home, "google")
    assert enabled is False
    assert disabled is True


def test_recover_at_startup_makes_zero_install_calls_for_nested_google(tmp_path, monkeypatch):
    """A profile using Gemini with plugins/model-providers/google installed triggers zero installs."""
    from hermes_cli.left_core_migration import migrate as left_core_migrate

    vox_home = tmp_path / "vox"
    google_dir = vox_home / "plugins" / "model-providers" / "google"
    google_dir.mkdir(parents=True)
    (google_dir / "plugin.yaml").write_text("name: google\n", encoding="utf-8")
    (vox_home / "config.yaml").write_text("model:\n  provider: gemini\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(vox_home))

    install_calls: list[str] = []
    monkeypatch.setattr(
        left_core_migrate,
        "_install_into",
        lambda home, consent=None: (lambda plugin: install_calls.append(plugin) or {"ok": True}),
    )

    installed = left_core_migrate.recover_at_startup(gateway_start=True)
    assert installed == []
    assert install_calls == []


@pytest.mark.asyncio
async def test_recover_secondary_plugins_bounded_does_not_stall_and_reconciles_on_late_finish(
    tmp_path, monkeypatch
):
    """A slow secondary plugin install releases startup promptly and triggers reconcile when done."""
    started = threading.Event()
    release = threading.Event()

    def slow_recover(home, *, hydrate_secrets=True):
        started.set()
        release.wait(timeout=5.0)
        return ["google"]

    monkeypatch.setattr("gateway.run_startup.recover_left_core_in", slow_recover)

    runner = SimpleNamespace(
        _running=True,
        _sessions_only=False,
        _note_profile_installs=MagicMock(),
        _schedule_platform_reconcile=MagicMock(),
    )
    vox_home = tmp_path / "vox"
    vox_home.mkdir()

    try:
        installed = await asyncio.wait_for(
            recover_secondary_plugins_bounded(runner, "vox", vox_home, timeout=0.05),
            timeout=2.0,
        )
        assert installed == []
        assert started.wait(timeout=2.0)
        # Releasing the daemon thread triggers late install note + platform reconcile.
        release.set()
        await async_wait_until(
            lambda: runner._schedule_platform_reconcile.called,
            timeout=3.0,
            what="late secondary recovery reconcile callback",
        )
        runner._note_profile_installs.assert_called_once_with("vox", ["google"])
        runner._schedule_platform_reconcile.assert_called_once_with("vox", "plugin-installed")
    finally:
        release.set()


def test_plugin_present_excludes_flat_init_only_plugin_dir_from_category_recursion(tmp_path):
    """A flat plugin dir containing only __init__.py (no manifest) must not act as a category dir."""
    home = tmp_path / "home"
    flat_init_only = home / "plugins" / "flat-init-plugin"
    (flat_init_only / "google").mkdir(parents=True)
    (flat_init_only / "__init__.py").write_text("", encoding="utf-8")
    (flat_init_only / "google" / "__init__.py").write_text("", encoding="utf-8")

    assert plugin_present("google", home) is False
    assert plugin_tree_dir("google", home) is None


@pytest.mark.asyncio
async def test_late_secondary_plugin_install_before_running_flushes_on_running(tmp_path, monkeypatch):
    """An install completing after the head-start cap but before _running flips is flushed once running."""
    from gateway.run_fast_boot import flush_pending_late_plugin_reconciles

    profile_home = tmp_path / "vox"
    profile_home.mkdir()
    started = threading.Event()
    release = threading.Event()

    def slow_recover(_home, *, hydrate_secrets=True):
        started.set()
        release.wait(timeout=5.0)
        return ["feishu"]

    monkeypatch.setattr("gateway.run_startup.recover_left_core_in", slow_recover)
    noted: list[tuple[str, list[str]]] = []
    reconciled: list[tuple[str, str]] = []
    runner = SimpleNamespace(
        _running=False,
        _note_profile_installs=lambda p, items: noted.append((p, list(items))),
        _schedule_platform_reconcile=lambda p, reason: reconciled.append((p, reason)),
    )

    installed = await recover_secondary_plugins_bounded(runner, "vox", profile_home, timeout=0.05)
    assert installed == []
    await async_wait_until(started.is_set, timeout=3.0, what="slow recovery start")
    release.set()

    await async_wait_until(lambda: bool(noted), timeout=3.0, what="late recovery completion")
    assert noted == [("vox", ["feishu"])]
    assert reconciled == []
    assert "vox" in getattr(runner, "_pending_late_plugin_reconciles", set())

    runner._running = True
    flush_pending_late_plugin_reconciles(runner)
    assert reconciled == [("vox", "plugin-installed")]
    assert not getattr(runner, "_pending_late_plugin_reconciles", set())


@pytest.mark.asyncio
async def test_secondary_recovery_deduplicates_in_flight_calls_per_home(tmp_path, monkeypatch):
    """Concurrent bounded recovery calls for the same profile home share one worker thread."""
    profile_home = tmp_path / "vox"
    profile_home.mkdir()
    started = threading.Event()
    release = threading.Event()
    calls = 0

    def slow_recover(_home, *, hydrate_secrets=True):
        nonlocal calls
        calls += 1
        started.set()
        release.wait(timeout=5.0)
        return ["google"]

    monkeypatch.setattr("gateway.run_startup.recover_left_core_in", slow_recover)
    runner = SimpleNamespace(_running=True)

    first = asyncio.create_task(recover_secondary_plugins_bounded(runner, "vox", profile_home, timeout=2.0))
    await async_wait_until(started.is_set, timeout=3.0, what="first recovery start")
    second = asyncio.create_task(recover_secondary_plugins_bounded(runner, "vox", profile_home, timeout=2.0))
    release.set()

    res1, res2 = await asyncio.gather(first, second)
    assert calls == 1
    assert res1 == ["google"]
    assert res2 == ["google"]


def test_load_catalog_for_category_platform_matches_full_and_skips_unrelated_yamls(tmp_path, monkeypatch):
    """Category-filtered catalog loader matches full load_catalog() without parsing unrelated YAMLs."""
    import hermes_cli.plugin_catalog as catalog

    sha = "a" * 40
    (tmp_path / "p_block.yaml").write_text(
        f"name: p_block\nrepo: https://github.com/example/p1\nsha: {sha}\ncategory: platform\n",
        encoding="utf-8",
    )
    (tmp_path / "p_quoted.yaml").write_text(
        f"name: p_quoted\nrepo: https://github.com/example/p2\nsha: {sha}\ncategory: 'platform'\n",
        encoding="utf-8",
    )
    (tmp_path / "p_flow.yaml").write_text(
        f"{{name: p_flow, repo: 'https://github.com/example/p3', sha: '{sha}', category: \"platform\"}}\n",
        encoding="utf-8",
    )
    (tmp_path / "d_comment.yaml").write_text(
        f"# category: platform\nname: d_comment\nrepo: https://github.com/example/d1\nsha: {sha}\ncategory: desktop\n",
        encoding="utf-8",
    )
    (tmp_path / "d_other.yaml").write_text(
        f"name: d_other\nrepo: https://github.com/example/d2\nsha: {sha}\ncategory: tools\n",
        encoding="utf-8",
    )

    parsed_files: list[str] = []
    real_safe_load = catalog.yaml.safe_load

    def spy_safe_load(text):
        parsed_files.append(text)
        return real_safe_load(text)

    monkeypatch.setattr(catalog.yaml, "safe_load", spy_safe_load)
    # Clear caches so fresh scan runs on tmp_path.
    with catalog._CATALOG_CACHE_LOCK:
        catalog._CATALOG_CACHE.clear()
        catalog._CATEGORY_CATALOG_CACHE.clear()

    platforms = catalog.load_catalog_for_category("platform", tmp_path)
    assert [e.name for e in platforms] == ["p_block", "p_flow", "p_quoted"]
    assert not any("d_other" in body for body in parsed_files), "unrelated YAML must not be parsed"

    full_platforms = [e.name for e in catalog.load_catalog(tmp_path) if e.category == "platform"]
    assert [e.name for e in platforms] == full_platforms
