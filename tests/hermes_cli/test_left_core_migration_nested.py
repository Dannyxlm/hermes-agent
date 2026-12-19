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
