"""Tests for streaming browser profile archive downloads (POST /api/profiles/{name}/export/download)."""

from __future__ import annotations

import asyncio
import errno
import gzip
import io
import json
import os
import signal
import tarfile
import tempfile
import threading
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient


def _seed_named_profile(hermes_home: Path, name: str = "work") -> Path:
    profile_dir = hermes_home / "profiles" / name
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "config.yaml").write_text(
        "model:\n  default: test/model\napi_key: sk-proj-1234567890abcdefghijklmnop1234\n",
        encoding="utf-8",
    )
    (profile_dir / "SOUL.md").write_text("# Work Agent\nHelpful assistant.\n", encoding="utf-8")
    (profile_dir / ".env").write_text(
        "OPENAI_API_KEY=sk-proj-9999999999zzzzzzzzzzzzzzzz9999\n",
        encoding="utf-8",
    )
    (profile_dir / "auth.json").write_text(
        json.dumps({"access_token": "oauth-secret-token-value-12345678"}),
        encoding="utf-8",
    )
    (profile_dir / "envelope.json").write_text(
        json.dumps({"token": {"encoding": "plain", "value": "envelope-secret-value-9876"}}),
        encoding="utf-8",
    )
    skill_dir = profile_dir / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("---\nname: demo-skill\n---\nDemo body.\n", encoding="utf-8")
    return profile_dir


def _extract_members(raw_bytes: bytes) -> dict[str, bytes]:
    members: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(raw_bytes), mode="r:gz") as tf:
        for info in tf.getmembers():
            if info.isfile():
                extracted = tf.extractfile(info)
                assert extracted is not None
                members[info.name] = extracted.read()
    return members


@pytest.fixture
def env(tmp_path, monkeypatch):
    from hermes_cli import profiles as profiles_mod
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app

    hermes_home = tmp_path / "hermes-home"
    hermes_home.mkdir()
    (hermes_home / "config.yaml").write_text("model:\n  default: test/default\n", encoding="utf-8")
    (hermes_home / "SOUL.md").write_text("# Default Agent\n", encoding="utf-8")
    (hermes_home / ".env").write_text("OPENAI_API_KEY=sk-proj-defaultsecret1234567890abcdef\n", encoding="utf-8")
    (hermes_home / "auth.json").write_text('{"access_token":"default-auth-secret"}', encoding="utf-8")
    (hermes_home / "state.db").write_bytes(b"SQLite format 3\x00fake")

    export_tmp = tmp_path / "export-tmp"
    export_tmp.mkdir()

    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(profiles_mod, "_get_default_hermes_home", lambda: hermes_home)
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda *a, **kw: hermes_home)
    monkeypatch.setattr(tempfile, "tempdir", str(export_tmp))

    client = TestClient(app, raise_server_exceptions=False)
    client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return {
        "app": app,
        "client": client,
        "export_tmp": export_tmp,
        "hermes_home": hermes_home,
        "token_header": _SESSION_HEADER_NAME,
        "token": _SESSION_TOKEN,
    }


def test_export_download_streams_valid_targz_with_overlay_and_cleans_temp_dir(env):
    _seed_named_profile(env["hermes_home"], "work")
    overlay = {"version": 1, "skin": "mono", "mode": "dark", "profileColor": "#e91e63"}

    resp = env["client"].post(
        "/api/profiles/work/export/download",
        json={"extra_files": {"desktop.json": json.dumps(overlay)}},
    )

    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("application/gzip")
    assert "attachment" in resp.headers.get("content-disposition", "")
    assert 'filename="work.tar.gz"' in resp.headers.get("content-disposition", "")
    assert "no-store" in resp.headers.get("cache-control", "")
    assert resp.headers.get("x-content-type-options") == "nosniff"

    members = _extract_members(resp.content)
    assert "work/SOUL.md" in members
    assert b"Helpful assistant." in members["work/SOUL.md"]
    assert "work/skills/demo-skill/SKILL.md" in members
    assert json.loads(members["work/desktop.json"].decode("utf-8")) == overlay

    # Secret-stripping parity with export_profile: credential files excluded, inline secrets redacted.
    assert "work/.env" not in members
    assert "work/auth.json" not in members
    assert b"sk-proj-1234567890abcdefghijklmnop1234" not in members["work/config.yaml"]
    assert b"envelope-secret-value-9876" not in members["work/envelope.json"]
    for content in members.values():
        assert b"sk-proj-9999999999zzzzzzzzzzzzzzzz9999" not in content

    # Staging temp directory must be removed once the response completes.
    assert list(env["export_tmp"].iterdir()) == []


@pytest.mark.platforms("posix")
@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root ignores read-only modes")
@pytest.mark.parametrize("name", ["default", "work"])
@pytest.mark.parametrize("mode", [0o444, 0o555])
def test_export_download_scrubs_read_only_staged_text_and_preserves_source(env, name, mode):
    home = env["hermes_home"]
    profile = home if name == "default" else _seed_named_profile(home, name)
    file = profile / "skills" / "demo" / "SKILL.md"
    file.parent.mkdir(parents=True)
    marker = json.dumps({"encoding": "plain", "value": "demo-label"})
    file.write_text(marker, encoding="utf-8")
    file.chmod(mode)
    link = file.with_name("linked.md")
    link.symlink_to(file)

    resp = env["client"].post(f"/api/profiles/{name}/export/download", json={})
    assert resp.status_code == 200
    assert file.read_text(encoding="utf-8") == marker
    assert file.stat().st_mode & 0o777 == mode
    assert link.is_symlink() and link.resolve() == file.resolve()
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz") as tf:
        for leaf in ("SKILL.md", "linked.md"):
            member = tf.getmember(f"{name}/skills/demo/{leaf}")
            assert member.isfile()
            if leaf == "SKILL.md":
                assert member.mode & 0o777 == mode
            assert json.loads(tf.extractfile(member).read()) == {"encoding": "plain", "value": "***"}
    assert list(env["export_tmp"].iterdir()) == []


@pytest.mark.platforms("posix")
@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root ignores read-only modes")
def test_export_download_replaces_only_the_staged_read_only_overlay(env):
    path = env["hermes_home"] / "desktop.json"
    path.write_text("{}", encoding="utf-8")
    path.chmod(0o444)
    overlay = {"version": 1}
    resp = env["client"].post("/api/profiles/default/export/download",
                              json={"extra_files": {"desktop.json": json.dumps(overlay)}})
    assert resp.status_code == 200
    assert path.read_text(encoding="utf-8") == "{}"
    assert path.stat().st_mode & 0o777 == 0o444
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz") as tf:
        member = tf.getmember("default/desktop.json")
        assert member.isfile() and member.mode & 0o777 == 0o444
        assert json.loads(tf.extractfile(member).read()) == overlay
    assert list(env["export_tmp"].iterdir()) == []


@pytest.mark.platforms("posix")
@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root ignores read-only modes")
@pytest.mark.parametrize("name", ["default", "work"])
def test_export_download_handles_nested_read_only_skills(env, name):
    profile = env["hermes_home"] if name == "default" else _seed_named_profile(env["hermes_home"], name)
    folder = profile / "skills" / "pack"
    locked = folder / "locked"
    locked.mkdir(parents=True)
    path = locked / "SKILL.md"
    marker = json.dumps({"encoding": "plain", "value": "demo-label"})
    path.write_text(marker, encoding="utf-8")
    path.chmod(0o444)
    link = locked / "reference.md"
    link.symlink_to(path)
    locked.chmod(0o555)
    folder.chmod(0o555)
    try:
        resp = env["client"].post(f"/api/profiles/{name}/export/download", json={})
        assert resp.status_code == 200
        with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz") as archive:
            group = f"{name}/skills/pack/locked"
            assert archive.getmember(group).mode & 0o777 == 0o555
            assert archive.getmember(f"{group}/SKILL.md").mode & 0o777 == 0o444
            for leaf in ("SKILL.md", "reference.md"):
                item = archive.getmember(f"{group}/{leaf}")
                assert item.isfile()
                assert json.loads(archive.extractfile(item).read()) == {"encoding": "plain", "value": "***"}
        assert path.read_text(encoding="utf-8") == marker
        assert path.stat().st_mode & 0o777 == 0o444
        assert locked.stat().st_mode & 0o777 == folder.stat().st_mode & 0o777 == 0o555
        assert link.is_symlink() and link.resolve() == path
        assert list(env["export_tmp"].iterdir()) == []
    finally:
        folder.chmod(0o755)
        locked.chmod(0o755)


@pytest.mark.platforms("posix")
def test_export_download_refuses_if_read_only_stage_cannot_be_scrubbed(env):
    locked = env["hermes_home"] / "skills" / "locked"
    locked.mkdir(parents=True)
    path = locked / "SKILL.md"
    # The worker cannot mask unreadable text, even when its private copy is writable.
    marker = b"unreadable\xff"
    path.write_bytes(marker)
    path.chmod(0o444)
    locked.chmod(0o555)
    try:
        resp = env["client"].post("/api/profiles/default/export/download", json={})
        assert resp.status_code == 500
        assert "application/gzip" not in resp.headers.get("content-type", "")
        assert path.read_bytes() == marker
        assert path.stat().st_mode & 0o777 == 0o444
        assert list(env["export_tmp"].iterdir()) == []
    finally:
        locked.chmod(0o755)


@pytest.mark.platforms("posix")
def test_export_download_extra_files_replaces_symlink_and_rejects_symlinked_parent(env, tmp_path):
    profile_dir = _seed_named_profile(env["hermes_home"], "work")
    outside_file = tmp_path / "live-target.json"
    outside_file.write_text('{"sentinel":"keep-me"}', encoding="utf-8")
    (profile_dir / "desktop.json").symlink_to(outside_file)

    overlay = {"version": 1, "skin": "mono"}
    resp = env["client"].post(
        "/api/profiles/work/export/download",
        json={"extra_files": {"desktop.json": json.dumps(overlay)}},
    )
    assert resp.status_code == 200, resp.text
    assert outside_file.read_text(encoding="utf-8") == '{"sentinel":"keep-me"}'

    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz") as tf:
        info = tf.getmember("work/desktop.json")
        assert info.isfile() and not info.issym()
        extracted = tf.extractfile(info)
        assert extracted is not None
        assert json.loads(extracted.read().decode("utf-8")) == overlay

    outside_dir = tmp_path / "live-dir"
    outside_dir.mkdir()
    (profile_dir / "linked").symlink_to(outside_dir)
    nested_resp = env["client"].post(
        "/api/profiles/work/export/download",
        json={"extra_files": {"linked/nested.json": '{"bad":true}'}},
    )
    assert nested_resp.status_code == 400
    assert not (outside_dir / "nested.json").exists()
    assert list(env["export_tmp"].iterdir()) == []


def test_export_download_ignores_client_output_path_and_preserves_json_export(env, tmp_path):
    _seed_named_profile(env["hermes_home"], "work")
    hijack = tmp_path / "should-not-be-written.tar.gz"

    resp = env["client"].post(
        "/api/profiles/work/export/download",
        json={"output": str(hijack), "extra_files": {}},
    )
    assert resp.status_code == 200, resp.text
    assert not hijack.exists()

    # Existing JSON host-path endpoint remains intact for Electron Desktop.
    host_out = tmp_path / "electron-out.tar.gz"
    json_resp = env["client"].post(
        "/api/profiles/work/export",
        json={"output": str(host_out), "extra_files": {}},
    )
    assert json_resp.status_code == 200, json_resp.text
    assert json_resp.json() == {"ok": True, "archive": str(host_out)}
    assert host_out.is_file()


@pytest.mark.parametrize("label", ["Work", "Default"])
@pytest.mark.parametrize("managed", [False, True])
def test_desktop_export_accepts_title_cased_profiles(env, tmp_path, label, managed):
    _seed_named_profile(env["hermes_home"])
    output = tmp_path / "chosen.tar.gz"
    response = env["client"].post(f"/api/profiles/{label}/export", json={} if managed else {"output": str(output)})
    assert response.status_code == 200
    archive = Path(response.json()["archive"])
    if managed:
        assert archive.parent == env["hermes_home"] / "profile-exports"
    else:
        assert archive == output
    assert f"{label.lower()}/SOUL.md" in _extract_members(archive.read_bytes())


def test_browser_export_requires_canonical_profile_name(env):
    _seed_named_profile(env["hermes_home"])
    response = env["client"].post("/api/profiles/Work/export/download", json={})
    assert response.status_code == 400
    assert not list(env["export_tmp"].iterdir())


def test_desktop_export_reports_invalid_managed_destination(env, monkeypatch):
    from hermes_cli import profiles

    _seed_named_profile(env["hermes_home"])

    def refuse(name):
        raise ValueError("Choose another destination")

    monkeypatch.setattr(profiles, "get_profile_export_path", refuse)
    response = env["client"].post("/api/profiles/work/export", json={})
    assert response.status_code == 400
    assert response.json()["detail"] == "Choose another destination"
    assert not list(env["export_tmp"].iterdir())


@pytest.mark.parametrize("cross_volume", [False, True])
def test_desktop_export_rechecks_owner_after_resolving_destination(env, monkeypatch, tmp_path, cross_volume):
    from hermes_cli import profiles

    work = _seed_named_profile(env["hermes_home"])
    destination = tmp_path / "archives" / "previous.tar.gz"
    destination.parent.mkdir()
    destination.write_bytes(b"previous")
    replace = os.replace

    def switch_owner():
        work.rename(work.with_name("parked"))
        _seed_named_profile(env["hermes_home"])

    def lookup(name):
        if not cross_volume:
            switch_owner()
        return destination

    def rename(source, target):
        if Path(target) == destination and Path(source).parent != destination.parent:
            switch_owner()
            raise OSError(errno.EXDEV, "Different volume")
        return replace(source, target)

    monkeypatch.setattr(profiles, "get_profile_export_path", lookup)
    if cross_volume:
        monkeypatch.setattr(os, "replace", rename)
    response = env["client"].post("/api/profiles/work/export", json={})
    assert response.status_code == 409
    assert destination.read_bytes() == b"previous"
    assert list(destination.parent.iterdir()) == [destination]
    assert not list(env["export_tmp"].iterdir())


def test_export_aborts_inside_a_large_tar_member_on_supervisor_loss(env, monkeypatch, tmp_path):
    from hermes_cli import profiles
    from hermes_cli.profiles_export_scrub import WebExport

    work = _seed_named_profile(env["hermes_home"])
    size = 2 * 1024**2
    (work / "payload.bin").write_bytes(b"x" * size)
    destination = tmp_path / "export.tar.gz"
    compressed_input = 0
    write = gzip.GzipFile.write

    def compress(stream, data):
        nonlocal compressed_input
        compressed_input += len(data)
        return write(stream, data)

    monkeypatch.setattr(gzip.GzipFile, "write", compress)
    web = WebExport(lambda text: text, 3 * size, lambda: compressed_input >= size // 4)
    with pytest.raises(RuntimeError, match="supervisor exited"):
        profiles.export_profile("work", str(destination), web=web)
    assert size // 4 <= compressed_input < size
    assert not destination.exists()
    assert not list(env["export_tmp"].iterdir())


def test_export_download_default_profile_respects_root_allowlist(env):
    resp = env["client"].post(
        "/api/profiles/default/export/download",
        json={"extra_files": {"desktop.json": '{"version":1}'}},
    )

    assert resp.status_code == 200, resp.text
    assert 'filename="default.tar.gz"' in resp.headers.get("content-disposition", "")
    members = _extract_members(resp.content)
    assert "default/SOUL.md" in members
    assert "default/desktop.json" in members
    assert "default/.env" not in members
    assert "default/auth.json" not in members
    assert "default/state.db" not in members
    assert list(env["export_tmp"].iterdir()) == []


def test_export_download_validates_profile_and_extra_files_without_creating_profile(env):
    missing = env["client"].post("/api/profiles/ghost/export/download", json={})
    assert missing.status_code == 404
    assert "ghost" in missing.json()["detail"]
    assert not (env["hermes_home"] / "profiles" / "ghost").exists()

    # Deleted / tombstoned profile must also 404.
    from hermes_constants import mark_named_profile_deleted

    tombstoned = _seed_named_profile(env["hermes_home"], "removed")
    mark_named_profile_deleted(tombstoned)
    deleted_resp = env["client"].post("/api/profiles/removed/export/download", json={})
    assert deleted_resp.status_code == 404

    # Invalid profile names are refused with 400.
    bad_name = env["client"].post("/api/profiles/bad..name/export/download", json={})
    assert bad_name.status_code == 400

    # Unsafe extra_files path fails with 400 and cleans up its temp staging dir.
    _seed_named_profile(env["hermes_home"], "work")
    bad_extra = env["client"].post(
        "/api/profiles/work/export/download",
        json={"extra_files": {"../escape.txt": "nope"}},
    )
    assert bad_extra.status_code == 400
    assert list(env["export_tmp"].iterdir()) == []


def test_export_download_rejects_drive_qualified_extra_file_components(env, tmp_path):
    from hermes_cli.archive_safe import write_staged_archive_file

    _seed_named_profile(env["hermes_home"], "work")
    staging = tmp_path / "stage"
    staging.mkdir()
    for rel in ("sub/D:escape.txt", "sub/D:/escape.txt", "a/c:nested/file.json"):
        with pytest.raises(ValueError):
            write_staged_archive_file(staging, rel, "nope")
        resp = env["client"].post(
            "/api/profiles/work/export/download",
            json={"extra_files": {rel: "nope"}},
        )
        assert resp.status_code == 400, f"expected 400 for {rel!r}, got {resp.status_code}"
    assert list(staging.iterdir()) == []
    assert list(env["export_tmp"].iterdir()) == []


@pytest.mark.platforms("posix")
def test_export_download_preserves_posix_colon_filename_round_trip(env, tmp_path):
    from hermes_cli import profiles as profiles_mod

    profile_dir = _seed_named_profile(env["hermes_home"], "work")
    notes_dir = profile_dir / "notes"
    notes_dir.mkdir()
    (notes_dir / "Q: planning.md").write_text("Quarter notes\n", encoding="utf-8")

    resp = env["client"].post("/api/profiles/work/export/download", json={})
    assert resp.status_code == 200, resp.text
    archive = tmp_path / "work.tar.gz"
    archive.write_bytes(resp.content)

    imported_dir = profiles_mod.import_profile(str(archive), name="work-copy")
    assert (imported_dir / "notes" / "Q: planning.md").read_text(encoding="utf-8") == "Quarter notes\n"


@pytest.mark.platforms("windows")
def test_export_download_windows_drive_qualified_extra_file_cannot_escape(env, tmp_path):
    _seed_named_profile(env["hermes_home"], "work")
    other_drive = "Z:" if env["export_tmp"].drive.upper() != "Z:" else "Y:"
    for rel in (f"sub/{other_drive}outside-target.txt", f"sub/{tmp_path.drive}outside-target.txt"):
        resp = env["client"].post(
            "/api/profiles/work/export/download",
            json={"extra_files": {rel: "overwritten"}},
        )
        assert resp.status_code == 400
    assert list(env["export_tmp"].iterdir()) == []


def test_export_download_requires_auth_header_and_rejects_query_token(env):
    _seed_named_profile(env["hermes_home"], "work")
    anon = TestClient(env["app"], raise_server_exceptions=False)

    no_auth = anon.post("/api/profiles/work/export/download", json={})
    assert no_auth.status_code == 401

    query_auth = anon.post(
        f"/api/profiles/work/export/download?token={env['token']}",
        json={},
    )
    assert query_auth.status_code == 401
    assert list(env["export_tmp"].iterdir()) == []


@pytest.mark.parametrize("download", [True, False])
def test_export_download_binds_target_profile_secret_scope(env, download, tmp_path):
    from agent.redact_vault_values import register_vault_redaction_value, clear_vault_redaction_values
    from hermes_cli.web_server_profiles import _hermes_home_scope
    from agent.redact_secret_sources import (
        SECRET_SOURCES_ORIGIN,
        publish_secret_source_values,
    )

    work_dir = _seed_named_profile(env["hermes_home"], "work")
    work_secret = "opaque-work-vault-token-7777"
    default_secret = "opaque-default-vault-token-8888"
    env_marker = "t8QJr13mMX7xyDm8N5K8vY2r"
    vault_marker = "test entry supplied in memory"
    with _hermes_home_scope(work_dir):
        register_vault_redaction_value(vault_marker)
    (work_dir / ".env").write_text(f"WORK_API_KEY={env_marker}\n", encoding="utf-8")
    (work_dir / "notes.md").write_text(
        f"work={work_secret}\nother={default_secret}\nnote {env_marker}\n{vault_marker}\n",
        encoding="utf-8",
    )

    publish_secret_source_values(
        work_dir,
        {"WORK_VAULT_TOKEN": work_secret},
        origin=SECRET_SOURCES_ORIGIN,
    )
    publish_secret_source_values(
        env["hermes_home"],
        {"DEFAULT_VAULT_TOKEN": default_secret},
        origin=SECRET_SOURCES_ORIGIN,
    )
    try:
        destination = tmp_path / "work.tgz"
        path = "/api/profiles/work/export" + ("/download" if download else "")
        resp = env["client"].post(path, json={"output": str(destination)})
        assert resp.status_code == 200, resp.text
        if not download:
            assert resp.json()["archive"] == str(tmp_path / "work.tar.gz")
        raw = resp.content if download else (tmp_path / "work.tar.gz").read_bytes()
        notes = _extract_members(raw)["work/notes.md"].decode("utf-8")
        assert work_secret not in notes
        assert env_marker not in notes
        assert vault_marker not in notes
        assert default_secret in notes
    finally:
        with _hermes_home_scope(work_dir):
            clear_vault_redaction_values()
        publish_secret_source_values(work_dir, {}, origin=SECRET_SOURCES_ORIGIN)
        publish_secret_source_values(env["hermes_home"], {}, origin=SECRET_SOURCES_ORIGIN)


def test_export_refuses_incomplete_policy_without_publishing(env, monkeypatch, tmp_path):
    from agent import redact

    _seed_named_profile(env["hermes_home"])
    destination = tmp_path / "old.tar.gz"
    destination.write_bytes(b"previous")
    monkeypatch.setattr(redact, "_collect_env_secret_values", lambda _scope: None)
    for path in ("/api/profiles/work/export", "/api/profiles/work/export/download"):
        resp = env["client"].post(path, json={"output": str(destination)})
        assert resp.status_code == 503
        assert "gzip" not in resp.headers["content-type"]
    assert destination.read_bytes() == b"previous"
    assert not list(env["export_tmp"].iterdir())


def test_export_refuses_unavailable_external_source_without_fetching_it(env, monkeypatch):
    from hermes_cli import env_loader

    work = _seed_named_profile(env["hermes_home"])
    (work / "config.yaml").write_text("secrets:\n  fixture:\n    enabled: true\n", encoding="utf-8")
    monkeypatch.setattr(env_loader, "hydrate_profile_secret_sources",
                        lambda *_: pytest.fail("Export must not trigger external lookups"))
    resp = env["client"].post("/api/profiles/work/export/download", json={})
    assert resp.status_code == 503
    assert not list(env["export_tmp"].iterdir())


@pytest.mark.parametrize("profile", ["default", "work"])
@pytest.mark.parametrize("state", ["failed", "absent", "changed"])
def test_export_requires_a_complete_current_source_snapshot(env, monkeypatch, profile, state):
    from agent.redact_secret_sources import publish_secret_source_values
    from agent.secret_sources import registry
    from agent.secret_sources.base import FetchResult, SecretSource
    from hermes_cli import env_loader

    home = env["hermes_home"]
    if profile != "default":
        home = _seed_named_profile(home)
    config = home / "config.yaml"
    initial = "secrets:\n  primary:\n    enabled: true\n  second:\n    enabled: true\n    map: old\n"
    config.write_text(initial, encoding="utf-8")
    calls = []

    class Fixture(SecretSource):
        def __init__(self, name):
            self.name = self.label = name

        def fetch(self, cfg, home_path):
            calls.append(self.name)
            if self.name == "second" and state == "failed":
                return FetchResult(error="synthetic fixture offline")
            name = f"EXPORT_{self.name.upper()}_TOKEN"
            return FetchResult(secrets={name: "fixture-" + cfg.get("map", "primary") + "-42"})

    sources = [Fixture("primary")]
    if state != "absent":
        sources.append(Fixture("second"))
    monkeypatch.setattr(registry, "list_sources", lambda **_: sources)
    for key in ("EXPORT_PRIMARY_TOKEN", "EXPORT_SECOND_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    load = (env_loader._apply_external_secret_sources if profile == "default"
            else env_loader.hydrate_profile_secret_sources)
    url = f"/api/profiles/{profile}/export/download"
    try:
        load(home)
        assert env_loader.get_secret_source_values(home)
        if state == "changed":
            config.write_text(initial.replace("old", "new-mapping"), encoding="utf-8")
        before = list(calls)
        response = env["client"].post(url, json={})
        assert response.status_code == 503
        assert calls == before
        assert not list(env["export_tmp"].iterdir())
        if state == "absent":
            sources.append(Fixture("second"))
        state = "healthy"
        env_loader.reset_secret_source_cache(home)
        assert env["client"].post(url, json={}).status_code == 503
        load(home)
        marker = env_loader.get_secret_source_values(home)["EXPORT_SECOND_TOKEN"]
        (home / "SOUL.md").write_text("notes " + marker, encoding="utf-8")
        config.write_text(config.read_text(encoding="utf-8") + "model: {}\n", encoding="utf-8")
        before = list(calls)
        response = env["client"].post(url, json={})
        assert response.status_code == 200
        notes = _extract_members(response.content)[f"{profile}/SOUL.md"]
        assert notes.startswith(b"notes ") and marker.encode() not in notes
        assert calls == before
    finally:
        env_loader.reset_secret_source_cache(home)
        publish_secret_source_values(home, {})
        for key in ("EXPORT_PRIMARY_TOKEN", "EXPORT_SECOND_TOKEN"):
            os.environ.pop(key, None)


@pytest.mark.parametrize("normal_release", [False, True])
def test_worker_reclaims_archive_on_supervisor_eof_and_after_final_ack(env, normal_release):
    from starlette.requests import Request
    from hermes_cli.profile_export import server

    _seed_named_profile(env["hermes_home"])
    request = Request({"type": "http", "app": env["app"], "method": "POST",
                       "path": "/api/profiles/work/export/download", "query_string": b"",
                       "headers": [(env["token_header"].lower().encode(), env["token"].encode())]})
    target = server._target(request, "work")
    with tempfile.TemporaryDirectory(prefix="hermes-profile-export-") as scratch:
        root = Path(scratch).resolve()
        worker = server._start(target, root)
        try:
            server._build(worker, target.payload({}))
            assert "work/SOUL.md" in _extract_members((root / "profile.tar.gz").read_bytes())
            if normal_release:
                worker.stdin.write(b"K")
            worker.stdin.close()  # EOF is also what an abrupt supervisor exit sends
            assert worker.wait(timeout=10) == 0
            assert not root.exists()
        finally:
            server._stop(worker, False)


@pytest.mark.parametrize("rewrite", [False, True])
def test_export_compares_config_bytes_across_timestamp_window(env, monkeypatch, rewrite):
    """A recent write ages out of the parse cache's digest window during a long export."""
    import utils
    from utils import files
    from hermes_cli.profile_export import server

    path = _seed_named_profile(env["hermes_home"]) / "config.yaml"
    path.write_text("model: a\n", encoding="utf-8")
    fixed = files.file_signature(path.stat())
    real_signature = files.file_signature

    def coarse_clock(st):
        return fixed if st.st_ino == fixed[2] else real_signature(st)

    monkeypatch.setattr(utils, "file_signature", coarse_clock)
    monkeypatch.setattr(files, "file_signature", coarse_clock)
    monkeypatch.setattr(files, "mtime_is_racy", lambda _: True)
    build = server._build

    def after_copy(process, payload):
        build(process, payload)
        if rewrite:
            path.write_text("model: b\n", encoding="utf-8")
        monkeypatch.setattr(files, "mtime_is_racy", lambda _: False)

    monkeypatch.setattr(server, "_build", after_copy)
    response = env["client"].post("/api/profiles/work/export/download", json={})
    assert response.status_code == (409 if rewrite else 200)
    assert not list(env["export_tmp"].iterdir())


@pytest.mark.parametrize("change", ["owner", "authorization", "policy", "config", "size"])
def test_export_revalidates_before_publishing(env, tmp_path, monkeypatch, change):
    from hermes_cli.profile_export import server
    from hermes_cli import web_server
    from agent.redact_secret_sources import publish_secret_source_values

    work = _seed_named_profile(env["hermes_home"])
    destination = tmp_path / "old.tar.gz"
    destination.write_bytes(b"previous")
    build = server._build

    def replace_owner():
        work.rename(work.with_name("parked"))
        _seed_named_profile(env["hermes_home"])

    def build_then_change(process, payload):
        build(process, payload)
        changes = {
            "owner": replace_owner,
            "policy": lambda: publish_secret_source_values(work, {"TEAM_TOKEN": "extra-late-mask-value-42"}),
            "config": lambda: (work / "config.yaml").write_text("model: {}\n", encoding="utf-8"),
            "authorization": lambda: monkeypatch.setattr(web_server, "_SESSION_TOKEN", "different-session"),
        }
        if change in changes:
            changes[change]()

    if change == "size":
        monkeypatch.setattr(server, "_MAX_BYTES", 4)
    monkeypatch.setattr(server, "_build", build_then_change)
    try:
        resp = env["client"].post("/api/profiles/work/export", json={"output": str(destination)})
        assert resp.status_code == {"owner": 409, "authorization": 401, "policy": 409,
                                    "config": 409, "size": 413}[change]
        assert destination.read_bytes() == b"previous"
        assert not list(env["export_tmp"].iterdir())
    finally:
        publish_secret_source_values(work, {})


def test_export_download_enforces_native_http_profile_scope(env, monkeypatch):
    from hermes_cli.dashboard_auth import native_http

    work_dir = _seed_named_profile(env["hermes_home"], "work")
    _seed_named_profile(env["hermes_home"], "other")

    async def fake_auth(request):
        if request.headers.get("x-test-native-scope") == "work":
            request.state.native_http_principal = {"profile_id": str(work_dir.resolve())}
            try:
                await native_http._check_profile_scope(request, str(work_dir.resolve()))
            except PermissionError:
                from starlette.responses import JSONResponse
                return JSONResponse({"error": "profile_scope_mismatch"}, status_code=403)
        return None

    monkeypatch.setattr(native_http, "authenticate_native_http", fake_auth)

    scoped = TestClient(env["app"], raise_server_exceptions=False)
    ok_resp = scoped.post(
        "/api/profiles/work/export/download",
        headers={"x-test-native-scope": "work"},
        json={},
    )
    assert ok_resp.status_code == 200, ok_resp.text

    denied = scoped.post(
        "/api/profiles/other/export/download",
        headers={"x-test-native-scope": "work"},
        json={},
    )
    assert denied.status_code == 403
    assert list(env["export_tmp"].iterdir()) == []


async def _download(env, peer_gone, send):
    body_sent = False

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": b"{}", "more_body": False}
        await peer_gone.wait()
        return {"type": "http.disconnect"}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/profiles/work/export/download",
        "raw_path": b"/api/profiles/work/export/download",
        "query_string": b"",
        "headers": [
            (b"host", b"127.0.0.1:9119"),
            (b"content-type", b"application/json"),
            (b"content-length", b"2"),
            (env["token_header"].lower().encode("ascii"), env["token"].encode("ascii")),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 9119),
    }
    await env["app"](scope, receive, send)


@pytest.mark.asyncio
async def test_export_download_cleans_temp_dir_on_mid_stream_disconnect(env):
    _seed_named_profile(env["hermes_home"], "work")
    (env["hermes_home"] / "profiles" / "work" / "payload.bin").write_bytes(b"A" * 200_000)
    sent_status: list[int] = []
    sent_chunks = 0
    peer_gone = asyncio.Event()

    async def send(message):
        nonlocal sent_chunks
        if message["type"] == "http.response.start":
            sent_status.append(message["status"])
        elif message["type"] == "http.response.body":
            sent_chunks += 1
            peer_gone.set()
            raise ConnectionResetError("client disconnected mid-stream")

    with pytest.raises(ConnectionResetError):
        await _download(env, peer_gone, send)
    assert sent_status == [200]
    assert sent_chunks == 1
    assert list(env["export_tmp"].iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["disconnect", "timeout"])
async def test_stalled_download_releases_worker_and_allows_retry(env, monkeypatch, outcome):
    from hermes_cli.profile_export import server
    from tests.waiting import async_wait_until

    profile = _seed_named_profile(env["hermes_home"])
    # Exceed the middleware's body buffers so FileResponse actually blocks.
    (profile / "payload.bin").write_bytes(os.urandom(2 * 1024**2))
    peer_gone, sending = asyncio.Event(), asyncio.Event()
    if outcome == "timeout":
        monkeypatch.setattr(server, "_SEND_IDLE_SECONDS", 0.5, raising=False)

    async def send(message):
        if message["type"] == "http.response.body":
            sending.set()
            await asyncio.Event().wait()

    job = asyncio.create_task(_download(env, peer_gone, send))
    try:
        await asyncio.wait_for(sending.wait(), 15)
        assert any(env["export_tmp"].iterdir())
        if outcome == "disconnect":
            peer_gone.set()
        await async_wait_until(lambda: not server._slot.locked(), timeout=5, what="export slot released")
        assert not list(env["export_tmp"].iterdir())
        response = await asyncio.to_thread(env["client"].post, "/api/profiles/work/export/download", json={})
        assert response.status_code == 200
        assert "work/SOUL.md" in _extract_members(response.content)
    finally:
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
    assert not list(env["export_tmp"].iterdir())


@pytest.mark.asyncio
async def test_cancellation_during_slow_worker_launch_reaps_before_slot_reopens(env, monkeypatch):
    from hermes_cli.profile_export import server

    _seed_named_profile(env["hermes_home"])
    loop = asyncio.get_running_loop()
    on_loop = threading.get_ident()
    entered = asyncio.Event()
    release = threading.Event()
    launched = []
    start = server._start

    def pause(target, root):
        launched.append(threading.get_ident())
        loop.call_soon_threadsafe(entered.set)
        if launched[0] != on_loop:
            assert release.wait(10)
        process = start(target, root)
        launched.append(process)
        return process

    async def send(message):
        pytest.fail("no response after cancellation")

    monkeypatch.setattr(server, "_start", pause)
    job = asyncio.create_task(_download(env, asyncio.Event(), send))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        job.cancel()
    finally:
        release.set()
        await asyncio.gather(job, return_exceptions=True)
    assert launched[0] != on_loop
    assert job.cancelled()
    assert launched[1].returncode is not None
    assert not server._slot.locked()
    assert not list(env["export_tmp"].iterdir())


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["disconnect", "cancel", "crash", "deadline"])
async def test_export_reaps_real_worker_and_releases_slot(env, monkeypatch, outcome):
    from hermes_cli.profile_export import server

    profile = _seed_named_profile(env["hermes_home"])
    original = (profile / "config.yaml").read_bytes()
    other = _seed_named_profile(env["hermes_home"], "other")
    destination = other / "expected-untouched.tar.gz"
    destination.write_bytes(b"previous")
    start = server._start
    worker_ready = asyncio.Queue()
    loop = asyncio.get_running_loop()
    peer_gone = asyncio.Event()
    sent_status = []

    def pause(target, root):
        # Stop the actual disposable interpreter before it receives input. Cancellation must
        # reap even a worker that cannot execute a Python signal handler or a finally block.
        process = start(target, root)
        process.send_signal(signal.SIGSTOP)
        loop.call_soon_threadsafe(worker_ready.put_nowait, process)
        return process

    async def send(message):
        if message["type"] == "http.response.start":
            sent_status.append(message["status"])

    with monkeypatch.context() as patch:
        patch.setattr(server, "_start", pause)
        if outcome == "deadline":
            patch.setattr(server, "_MAX_SECONDS", 0)
        job = asyncio.create_task(_download(env, peer_gone, send))
        process = await asyncio.wait_for(worker_ready.get(), 10)
        try:
            if outcome == "disconnect":
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env["app"]),
                                             base_url="http://127.0.0.1:9119") as client:
                    for name in ("work", "other"):
                        busy = await asyncio.wait_for(client.post(
                            f"/api/profiles/{name}/export", headers={env["token_header"]: env["token"]},
                            json={"output": str(destination)}), 10)
                        assert busy.status_code == 429
                peer_gone.set()
            elif outcome == "cancel":
                job.cancel()
            elif outcome == "crash":
                process.kill()
            if outcome == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(job, 10)
                assert not sent_status
            else:
                await asyncio.wait_for(job, 10)
                assert sent_status == [{"disconnect": 499, "crash": 500, "deadline": 504}[outcome]]
            assert process.returncode is not None
        finally:
            if process.returncode is None:
                process.kill()
                await asyncio.to_thread(process.wait)
            if not job.done():
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
    assert (profile / "config.yaml").read_bytes() == original
    assert destination.read_bytes() == b"previous"
    assert not list(env["export_tmp"].iterdir())
    response = await asyncio.to_thread(env["client"].post, "/api/profiles/work/export/download", json={})
    assert response.status_code == 200
    assert "work/SOUL.md" in _extract_members(response.content)
    assert not list(env["export_tmp"].iterdir())


def test_export_download_streams_through_webapp_relay_proxy(env, monkeypatch):
    from hermes_cli import webapp_relay_target as reach
    from hermes_cli.web_routers import webapp_relay_proxy as relay_mod

    _seed_named_profile(env["hermes_home"], "work")

    async def fake_resolve(_state, connection_id, rejected=None, background=False, actor_token=""):
        if connection_id != "remote-1":
            return None
        return reach.Target(
            connection_id="remote-1",
            label="Remote Box",
            base_url="http://remote.test",
            headers={env["token_header"]: env["token"]},
        )

    transport = httpx.ASGITransport(app=env["app"])
    monkeypatch.setattr(relay_mod, "_resolve", fake_resolve)
    monkeypatch.setattr(
        relay_mod,
        "relay_client",
        lambda _state: httpx.AsyncClient(transport=transport, follow_redirects=False),
    )

    resp = env["client"].post(
        "/api/relay/remote-1/api/profiles/work/export/download",
        json={"extra_files": {"desktop.json": '{"version":1,"skin":"slate"}'}},
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("application/gzip")
    assert 'filename="work.tar.gz"' in resp.headers.get("content-disposition", "")
    assert "no-store" in resp.headers.get("cache-control", "")
    assert resp.headers.get("x-content-type-options") == "nosniff"
    members = _extract_members(resp.content)
    assert "work/SOUL.md" in members
    assert json.loads(members["work/desktop.json"].decode("utf-8"))["skin"] == "slate"
    assert "work/.env" not in members
