"""Tests for the :9120/:9121 route+middleware parity manifest, :9121 503 contract, and webapp .gz emission."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
import shutil
import subprocess

import pytest
from starlette.testclient import TestClient

from hermes_cli.read_plane_manifest import (
    MANIFEST_SCHEMA_VERSION,
    build_read_plane_manifest,
    format_manifest_json,
    main as manifest_main,
)
from hermes_cli.web_server_read_plane import (
    READ_PLANE_ALLOWED_METHODS,
    READ_PLANE_UNSERVED_STATUS,
    create_read_plane_app,
)
from tui_gateway.mobile_widget_http import SNAPSHOT_PATH

REPO_ROOT = Path(__file__).resolve().parents[2]
WEBAPP_BUILD_SCRIPT = REPO_ROOT / "scripts" / "build" / "webapp.mjs"


def _seed_minimal_env(tmp_path: Path, monkeypatch) -> Path:
    from hermes_cli import profiles
    from hermes_cli.sqlite_safe_read import close_data_version_probes
    from tests.persistence_sqlite.core._fork_store import SessionDB

    close_data_version_probes()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = tmp_path / ".hermes"
    root.mkdir(parents=True, exist_ok=True)
    (root / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(profiles, "_get_default_hermes_home", lambda: root)
    monkeypatch.setattr(profiles, "_get_profiles_root", lambda: root / "profiles")

    db = SessionDB(db_path=root / "state.db")
    db.create_session("sess-u1a-1", source="desktop")
    db.append_message(session_id="sess-u1a-1", role="user", content="ping")
    db.connection.commit()
    db.close()
    return root


def test_manifest_includes_gateway_read_write_middleware_and_read_plane_routes():
    manifest = build_read_plane_manifest()

    assert manifest["schema_version"] == MANIFEST_SCHEMA_VERSION
    assert manifest["read_plane_allowed_methods"] == sorted(READ_PLANE_ALLOWED_METHODS)
    assert manifest["read_plane_unserved_status"] == 503

    gw_by_path = {entry["path"]: entry for entry in manifest["gateway_routes"]}
    rp_by_path = {entry["path"]: entry for entry in manifest["read_plane_routes"]}
    mw_by_path = {entry["path"]: entry for entry in manifest["middleware_routes"]}

    # Core :9120 GET/HEAD routes present
    for expected_get in (
        "/api/status",
        "/api/profiles/sessions",
        "/api/profiles/sessions/sidebar",
        "/api/profiles/projects/tree",
        "/api/sessions/{session_id}/messages",
        "/api/cron/jobs",
        "/api/skills",
        "/api/tools/toolsets",
    ):
        assert expected_get in gw_by_path, f"missing :9120 route {expected_get}"
        assert "GET" in gw_by_path[expected_get]["read_methods"]

    # :9120 write routes present with non-empty write_methods
    write_routes = [entry for entry in manifest["gateway_routes"] if entry["write_methods"]]
    assert len(write_routes) >= 20, "expected :9120 write routes in manifest"
    assert "POST" in gw_by_path["/api/cron/jobs"]["write_methods"]

    # _token_auth_seam middleware-intercepted paths (including invisible widget snapshot)
    assert SNAPSHOT_PATH in mw_by_path
    assert mw_by_path[SNAPSHOT_PATH]["middleware"] == "_token_auth_seam"
    assert mw_by_path[SNAPSHOT_PATH]["terminates_chain"] is True
    assert mw_by_path[SNAPSHOT_PATH]["methods"] == ["GET"]
    assert SNAPSHOT_PATH in gw_by_path
    assert gw_by_path[SNAPSHOT_PATH]["source"] == "_token_auth_seam"
    assert "/api/pool/claim" in mw_by_path
    assert "/api/peer/" in mw_by_path

    # Mounted :9121 routes: exact allowlist, strictly read-only, with durable message cursors
    expected_rp_paths = {
        "/api/health",
        "/api/profiles",
        "/api/config",
        "/api/gateway-connections",
        "/api/ui-preferences",
        "/api/auth/me",
        "/api/sessions/batch",
        "/api/sessions/list-membership",
        "/api/sessions/{session_id}",
        "/api/sessions/{session_id}/latest-descendant",
        "/api/sessions/{session_id}/timeline",
        "/api/fs/stat",
        "/api/desktop-plugins/list",
        "/api/desktop-plugins/read",
        "/api/cron/jobs",
        SNAPSHOT_PATH,
        "/api/sessions/{session_id}/messages",
        "/api/sessions/{session_id}/messages/{message_id}",
        "/api/profiles/projects/tree",
        "/api/profiles/sessions/sidebar",
        "/api/profiles/sessions",
        "/api/git/status",
        "/api/git/worktrees",
        "/api/git/branches",
        "/api/git/base-branches",
        "/api/skills",
        "/api/skills/content",
        "/api/tools/toolsets",
    }
    assert set(rp_by_path) == expected_rp_paths
    for path, entry in rp_by_path.items():
        assert entry["write_methods"] == [], f":9121 route {path} must not advertise write methods"
        assert set(entry["methods"]) <= READ_PLANE_ALLOWED_METHODS

    msg_entry = rp_by_path["/api/sessions/{session_id}/messages"]
    assert msg_entry["unsupported_query_params"] == []

    # WebSocket routes & static mounts exported for full nginx precedence parity
    ws_paths = {entry["path"] for entry in manifest["gateway_websocket_routes"]}
    assert "/api/ws" in ws_paths
    assert "/api/events" in ws_paths
    mount_paths = {entry["path"] for entry in manifest["gateway_mounts"]}
    assert "/assets" in mount_paths


def test_manifest_json_export_is_deterministic_and_cli_works(tmp_path, capsys):
    first = format_manifest_json(build_read_plane_manifest())
    second = format_manifest_json(build_read_plane_manifest())
    assert first == second
    assert first.endswith("\n")

    out_file = tmp_path / "nested" / "manifest.json"
    assert manifest_main(["--output", str(out_file)]) == 0
    assert out_file.read_text(encoding="utf-8") == first

    assert manifest_main(["--compact"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.count("\n") == 1
    assert json.loads(captured.out) == json.loads(first)


def test_read_plane_returns_503_for_unserved_routes_while_preserving_real_404(
    tmp_path, monkeypatch
):
    root = _seed_minimal_env(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_READ_PLANE_ONLY", "1")
    monkeypatch.setenv("HERMES_DASHBOARD_SESSION_TOKEN", "u1a-rp-token")

    app = create_read_plane_app(bound_host="127.0.0.1", bound_port=9121, webapp_home=root)
    headers = {"Host": "127.0.0.1", "X-Hermes-Session-Token": "u1a-rp-token"}

    with TestClient(app) as client:
        # 1. Malformed delta queries reach the shared REST validator
        for query in ("after_row_id=1", "have_cursor=cur-1", "return_cursor=true"):
            resp = client.get(f"/api/sessions/sess-u1a-1/messages?{query}", headers=headers)
            assert resp.status_code == 400, query

        # 2. Non-allowlisted routes (e.g. deploy skew / rollback) return 503 (never 404 or 400)
        for unserved in (
            "/api/status",
            "/api/sessions?changed_since=cursor",
            "/api/sessions/search",
            "/api/sessions/stats",
            "/api/desktop-plugins/root",
            "/api/auth/providers",
            "/auth/login?provider=stub",
            "/auth/callback",
            "/auth/logout",
            "/openapi.json",
            "/docs",
            "/redoc",
        ):
            resp = client.get(unserved, headers=headers)
            assert resp.status_code == READ_PLANE_UNSERVED_STATUS == 503, f"expected 503 for unserved {unserved}, got {resp.status_code}"
            assert "primary gateway" in resp.json()["detail"].lower()

        # 3. Genuine handler-level 404 on a mounted route is preserved (not converted to 503)
        missing_session = client.get("/api/sessions/does-not-exist/messages", headers=headers)
        assert missing_session.status_code == 404

        # 4. Security gates remain unchanged: unauth private -> 401, bad Host -> 400, POST -> 405
        assert client.get("/api/profiles/sessions", headers={"Host": "127.0.0.1"}).status_code == 401
        assert client.get("/api/cron/jobs", headers={"Host": "127.0.0.1"}).status_code == 401
        assert client.get("/api/health", headers={"Host": "evil.example.test"}).status_code == 400
        post_resp = client.post("/api/profiles/sessions", headers=headers)
        assert post_resp.status_code == 405
        assert post_resp.headers.get("allow") == "GET, HEAD, OPTIONS"


def test_webapp_build_emits_deterministic_gzip_sidecars_alongside_assets(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node binary not on PATH")

    product = tmp_path / "dist-webapp"
    assets = product / "assets"
    nested = assets / "chunks"
    nested.mkdir(parents=True)

    sample_files = {
        assets / "index-abc123.js": b"export const greeting = 'hello world';\n" * 64,
        assets / "index-abc123.css": b"body { color: #111; background: #fff; }\n" * 64,
        assets / "icon-abc123.svg": b"<svg xmlns='http://www.w3.org/2000/svg'><circle r='10'/></svg>\n",
        assets / "manifest-abc123.json": b'{"version":1,"items":["a","b","c"]}\n',
        nested / "lazy-def456.js": b"console.log('lazy chunk');\n" * 32,
    }
    for path, content in sample_files.items():
        path.write_bytes(content)

    # Non-compressible assets and non-asset files must NOT get .gz sidecars
    (assets / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\nfake-png")
    (assets / "font.woff2").write_bytes(b"wOF2fake-font")
    (product / "index.html").write_text("<!doctype html><html></html>\n", encoding="utf-8")
    symlink_target = tmp_path / "outside.js"
    symlink_target.write_bytes(b"outside")
    (assets / "linked.js").symlink_to(symlink_target)

    script = (
        "import { pathToFileURL } from 'node:url';\n"
        f"const mod = await import(pathToFileURL({json.dumps(str(WEBAPP_BUILD_SCRIPT))}).href);\n"
        f"const emitted = mod.compressStaticAssets({json.dumps(str(product))});\n"
        "console.log(JSON.stringify(emitted));\n"
    )
    run1 = subprocess.run([node, "--input-type=module", "-e", script], check=True, capture_output=True, text=True)
    emitted1 = json.loads(run1.stdout)

    expected_rel = sorted(
        f"{p.relative_to(product).as_posix()}.gz" for p in sample_files
    )
    assert emitted1 == expected_rel

    first_pass_bytes: dict[Path, bytes] = {}
    for orig, content in sample_files.items():
        gz_path = Path(f"{orig}.gz")
        assert orig.read_bytes() == content, "original asset must be preserved untouched"
        assert gz_path.exists(), f"missing .gz sidecar for {orig.name}"
        gz_bytes = gz_path.read_bytes()
        assert gz_bytes[:2] == b"\x1f\x8b"
        assert gz_bytes[4:8] == b"\x00\x00\x00\x00"  # deterministic zero MTIME
        assert gz_bytes[9] == 0x03  # normalized Unix OS byte
        assert gzip.decompress(gz_bytes) == content
        first_pass_bytes[gz_path] = gz_bytes

    assert not (assets / "logo.png.gz").exists()
    assert not (assets / "font.woff2.gz").exists()
    assert not (product / "index.html.gz").exists()
    assert not (assets / "linked.js.gz").exists()

    # Re-running compressStaticAssets is byte-for-byte deterministic
    run2 = subprocess.run([node, "--input-type=module", "-e", script], check=True, capture_output=True, text=True)
    assert json.loads(run2.stdout) == emitted1
    for gz_path, prev_bytes in first_pass_bytes.items():
        assert gz_path.read_bytes() == prev_bytes
