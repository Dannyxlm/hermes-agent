"""Tests for tools/skills_tool_policy.py — active-root containment, sibling/default profile
isolation, excluded archive directories, and scoped disabled-skill path disclosure."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

import hermes_constants
import tools.skills_tool as skills_tool_module
from agent import skill_utils
from hermes_cli.config_store import ConfigStore
from terminal_backends import hosted_scope as hosted_scope_mod
from tools.skills_tool import skill_view
from tools.skills_tool_policy import _should_disclose_disabled_skill_path


def _make_skill(
    skills_dir: Path, name: str, frontmatter_extra: str = "", body: str = "Step 1: Do the thing.", category=None,
) -> Path:
    skill_dir = skills_dir / category / name if category else skills_dir / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    content = (
        f"---\nname: {name}\ndescription: Description for {name}.\n"
        f"{frontmatter_extra}---\n\n# {name}\n\n{body}\n"
    )
    (skill_dir / "SKILL.md").write_text(content, encoding="utf-8")
    return skill_dir


class TestSkillViewHardeningAndDisabledPathDisclosure:
    """Direct-lookup exclusion / active-root ownership hardening and scoped disabled-skill path
    disclosure for managed-immutable fleet profiles."""

    @pytest.fixture(autouse=True)
    def _clean_state(self, monkeypatch):
        monkeypatch.delenv("HERMES_DESKTOP", raising=False)
        monkeypatch.delenv("HERMES_DESKTOP_MANAGED", raising=False)
        monkeypatch.delenv("TERMINAL_ENV", raising=False)
        monkeypatch.setattr(hermes_constants, "_default_hermes_root_memo", None)
        ConfigStore.clear_all_caches()
        skills_tool_module.clear_skills_cache()
        skill_utils._external_dirs_cache_clear()
        yield
        monkeypatch.setattr(hermes_constants, "_default_hermes_root_memo", None)
        ConfigStore.clear_all_caches()
        skills_tool_module.clear_skills_cache()
        skill_utils._external_dirs_cache_clear()

    @staticmethod
    def _setup_managed_release(tmp_path: Path, monkeypatch, install_mode: str | None = "managed-immutable"):
        release_root = tmp_path / "release-root"
        release_root.mkdir(parents=True, exist_ok=True)
        if install_mode is not None:
            (release_root / ".hermes-release.json").write_text(
                json.dumps({"install_mode": install_mode}), encoding="utf-8",
            )
        monkeypatch.setattr("hermes_cli._startup_fast.project_root_str", lambda: str(release_root))
        return release_root

    @staticmethod
    def _setup_profile_home(
        tmp_path: Path, monkeypatch, profile: str = "default", *,
        disabled: list[str] | None = None, external_dirs: list[Path] | None = None,
        create_dir: Path | None = None,
        trusted_project_dirs: list[Path] | None = None, terminal_backend: str | None = None,
        terminal_env_type: str | None = None,
    ) -> Path:
        hermes_root = tmp_path / "hermes-root"
        hermes_root.mkdir(parents=True, exist_ok=True)
        (hermes_root / "config.yaml").write_text("{}\n", encoding="utf-8")
        home = hermes_root if profile == "default" else hermes_root / "profiles" / profile
        (home / "skills").mkdir(parents=True, exist_ok=True)
        cfg: dict = {}
        skills_cfg: dict = {}
        if disabled:
            skills_cfg["disabled"] = disabled
        if create_dir is not None:
            skills_cfg["create_dir"] = str(create_dir)
        if external_dirs:
            skills_cfg["external_dirs"] = [str(d) for d in external_dirs]
        if trusted_project_dirs:
            skills_cfg["trusted_project_dirs"] = [str(d) for d in trusted_project_dirs]
        if skills_cfg:
            cfg["skills"] = skills_cfg
        if terminal_backend is not None:
            cfg["terminal"] = {"backend": terminal_backend}
        elif terminal_env_type is not None:
            cfg["terminal"] = {"env_type": terminal_env_type}
        (home / "config.yaml").write_text(json.dumps(cfg) + "\n", encoding="utf-8")
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setattr(hermes_constants, "_default_hermes_root_memo", None)
        ConfigStore.clear_all_caches()
        skills_tool_module.clear_skills_cache()
        skill_utils._external_dirs_cache_clear()
        return home

    @pytest.mark.parametrize("profile", ["default", "matisse", "atlas", "iris", "nuru", "vox"])
    def test_disabled_local_skill_discloses_path_for_approved_managed_profiles(
        self, tmp_path, monkeypatch, profile,
    ):
        self._setup_managed_release(tmp_path, monkeypatch, "managed-immutable")
        home = self._setup_profile_home(tmp_path, monkeypatch, profile, disabled=["disabled-local"])
        skill_dir = _make_skill(home / "skills", "disabled-local", category="ava", body="LOCAL SECRET")

        result = json.loads(skill_view("disabled-local", preprocess=False))

        assert result["success"] is False
        assert "disabled" in result["error"].lower()
        assert result.get("path") == str(skill_dir / "SKILL.md")
        assert "content" not in result
        assert "LOCAL SECRET" not in json.dumps(result)

    def test_disabled_external_dir_skill_discloses_path_on_managed_approved_profile(
        self, tmp_path, monkeypatch,
    ):
        self._setup_managed_release(tmp_path, monkeypatch, "managed-immutable")
        ext_root = tmp_path / "shared-skills"
        ext_skill_dir = _make_skill(ext_root, "shared-disabled", category="ava", body="SHARED SECRET")
        home = self._setup_profile_home(
            tmp_path, monkeypatch, "matisse",
            disabled=["shared-disabled"], external_dirs=[ext_root],
        )
        link_path = home / "skills" / "linked-shared"
        try:
            link_path.symlink_to(ext_skill_dir, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"symlinks unavailable: {exc}")

        direct = json.loads(skill_view("ava/shared-disabled", preprocess=False))
        via_link = json.loads(skill_view("linked-shared", preprocess=False))

        assert direct["success"] is False
        assert direct.get("path") == str(ext_skill_dir / "SKILL.md")
        assert "content" not in direct
        assert via_link["success"] is False
        assert via_link.get("path") == str(link_path / "SKILL.md")
        assert "content" not in via_link

    @pytest.mark.parametrize("profile", ["saige", "qa-dummy", "researcher"])
    def test_excluded_profiles_omit_path_on_disabled_skills(self, tmp_path, monkeypatch, profile):
        self._setup_managed_release(tmp_path, monkeypatch, "managed-immutable")
        home = self._setup_profile_home(tmp_path, monkeypatch, profile, disabled=["disabled-local"])
        _make_skill(home / "skills", "disabled-local", body="SECRET BODY")

        result = json.loads(skill_view("disabled-local", preprocess=False))

        assert result["success"] is False
        assert "disabled" in result["error"].lower()
        assert "path" not in result
        assert "content" not in result

    @pytest.mark.parametrize("install_mode, desktop_env", [
        (None, {}),
        ("managed-publication", {}),
        ("source", {}),
        ("managed-immutable", {"HERMES_DESKTOP": "1"}),
        ("managed-immutable", {"HERMES_DESKTOP_MANAGED": "1"}),
    ])
    def test_unmanaged_and_desktop_installs_omit_path_on_disabled_skills(
        self, tmp_path, monkeypatch, install_mode, desktop_env,
    ):
        self._setup_managed_release(tmp_path, monkeypatch, install_mode)
        for key, val in desktop_env.items():
            monkeypatch.setenv(key, val)
        home = self._setup_profile_home(tmp_path, monkeypatch, "default", disabled=["disabled-local"])
        _make_skill(home / "skills", "disabled-local", body="SECRET BODY")

        result = json.loads(skill_view("disabled-local", preprocess=False))

        assert result["success"] is False
        assert "disabled" in result["error"].lower()
        assert "path" not in result
        assert "content" not in result

    def test_malformed_release_metadata_fails_closed_for_disabled_path(self, tmp_path, monkeypatch):
        release_root = tmp_path / "broken-release"
        release_root.mkdir()
        (release_root / ".hermes-release.json").write_text("{invalid json", encoding="utf-8")
        monkeypatch.setattr("hermes_cli._startup_fast.project_root_str", lambda: str(release_root))
        home = self._setup_profile_home(tmp_path, monkeypatch, "default", disabled=["disabled-local"])
        _make_skill(home / "skills", "disabled-local", body="SECRET BODY")

        result = json.loads(skill_view("disabled-local", preprocess=False))

        assert result["success"] is False
        assert "path" not in result

    @pytest.mark.parametrize("disabled", [False, True])
    @pytest.mark.parametrize("target_kind", [
        "archive_dir", "curator_backup_file", "sibling_profile", "sibling_via_external", "outside_managed",
    ])
    def test_symlink_escape_rejected_for_enabled_and_disabled_lookups(
        self, tmp_path, monkeypatch, disabled, target_kind,
    ):
        self._setup_managed_release(tmp_path, monkeypatch, "managed-immutable")
        ext_root = tmp_path / "mounted-ext"
        ext_root.mkdir()
        home = self._setup_profile_home(
            tmp_path, monkeypatch, "matisse",
            disabled=["escape-skill", "ava/escape-skill", "secret-target"] if disabled else [],
            external_dirs=[ext_root],
        )
        hermes_root = home.parent.parent
        atlas_skill = _make_skill(
            hermes_root / "profiles" / "atlas" / "skills", "secret-target", body="ATLAS_SECRET",
        )
        archive_skill = _make_skill(
            home / "skills" / ".archive" / "20261229" / "ava", "secret-target", body="ARCHIVE_SECRET",
        )
        backup_skill = _make_skill(
            home / "skills" / ".curator_backups" / "20261229", "secret-target", body="BACKUP_SECRET",
        )
        outside_skill = _make_skill(tmp_path / "outside-unmounted", "secret-target", body="OUTSIDE_SECRET")

        def _link_dir(base: Path, target: Path):
            link = base / "ava" / "escape-skill"
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(target, target_is_directory=True)

        def _link_file(target_file: Path):
            link_dir = home / "skills" / "ava" / "escape-skill"
            link_dir.mkdir(parents=True, exist_ok=True)
            (link_dir / "SKILL.md").symlink_to(target_file)

        builders = {
            "archive_dir": lambda: _link_dir(home / "skills", archive_skill),
            "curator_backup_file": lambda: _link_file(backup_skill / "SKILL.md"),
            "sibling_profile": lambda: _link_dir(home / "skills", atlas_skill),
            "sibling_via_external": lambda: _link_dir(ext_root, atlas_skill),
            "outside_managed": lambda: _link_dir(home / "skills", outside_skill),
        }
        try:
            builders[target_kind]()
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"symlinks unavailable: {exc}")

        for lookup in ("ava/escape-skill", "escape-skill", "secret-target"):
            result = json.loads(skill_view(lookup, preprocess=False))
            assert result["success"] is False, (target_kind, lookup, result)
            assert "content" not in result
            assert "path" not in result
            assert "skill_dir" not in result
            serialized = json.dumps(result)
            for secret in ("ATLAS_SECRET", "ARCHIVE_SECRET", "BACKUP_SECRET", "OUTSIDE_SECRET"):
                assert secret not in serialized

    @pytest.mark.parametrize("disabled", [False, True])
    def test_unmanaged_symlink_to_archive_or_sibling_profile_still_rejected(
        self, tmp_path, monkeypatch, disabled,
    ):
        self._setup_managed_release(tmp_path, monkeypatch, None)
        home = self._setup_profile_home(
            tmp_path, monkeypatch, "matisse",
            disabled=["sib-link", "arch-link", "secret-sib", "secret-arch"] if disabled else [],
        )
        hermes_root = home.parent.parent
        atlas_skill = _make_skill(
            hermes_root / "profiles" / "atlas" / "skills", "secret-sib", body="UNMANAGED_ATLAS_SECRET",
        )
        archive_skill = _make_skill(
            home / "skills" / ".archive" / "20261229" / "ava", "secret-arch", body="UNMANAGED_ARCHIVE_SECRET",
        )
        try:
            (home / "skills" / "sib-link").symlink_to(atlas_skill, target_is_directory=True)
            (home / "skills" / "arch-link").symlink_to(archive_skill, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"symlinks unavailable: {exc}")

        for lookup in ("sib-link", "secret-sib", "arch-link", "secret-arch"):
            result = json.loads(skill_view(lookup, preprocess=False))
            assert result["success"] is False, (lookup, result)
            assert "content" not in result
            assert "path" not in result
            serialized = json.dumps(result)
            assert "UNMANAGED_ATLAS_SECRET" not in serialized
            assert "UNMANAGED_ARCHIVE_SECRET" not in serialized

    def test_tier_project_disabled_skill_omits_path_on_managed_profile(self, tmp_path, monkeypatch):
        self._setup_managed_release(tmp_path, monkeypatch, "managed-immutable")
        project = tmp_path / "trusted-repo"
        (project / ".git").mkdir(parents=True)
        _make_skill(project / ".hermes" / "skills", "proj-disabled", body="PROJECT SECRET")
        self._setup_profile_home(
            tmp_path, monkeypatch, "default",
            disabled=["proj-disabled"], trusted_project_dirs=[project],
        )
        monkeypatch.chdir(project)
        monkeypatch.setattr(skill_utils, "is_quarantined_project_skill", lambda _p: False)

        result = json.loads(skill_view("proj-disabled", preprocess=False))

        assert result["success"] is False
        assert "disabled" in result["error"].lower()
        assert "path" not in result
        assert "content" not in result

    @pytest.mark.parametrize("backend", ["docker", "modal", "ssh", "daytona", "vercel_sandbox"])
    def test_remote_backends_omit_path_on_disabled_skills(self, tmp_path, monkeypatch, backend):
        self._setup_managed_release(tmp_path, monkeypatch, "managed-immutable")
        home = self._setup_profile_home(tmp_path, monkeypatch, "default", disabled=["disabled-local"])
        _make_skill(home / "skills", "disabled-local", body="SECRET BODY")
        monkeypatch.setenv("TERMINAL_ENV", backend)

        result = json.loads(skill_view("disabled-local", preprocess=False))

        assert result["success"] is False
        assert "disabled" in result["error"].lower()
        assert "path" not in result
        assert "content" not in result

    def test_config_remote_backend_and_hosted_scope_omit_disabled_path(self, tmp_path, monkeypatch):
        self._setup_managed_release(tmp_path, monkeypatch, "managed-immutable")
        home = self._setup_profile_home(
            tmp_path, monkeypatch, "default", disabled=["disabled-local"], terminal_backend="docker",
        )
        skill_dir = _make_skill(home / "skills", "disabled-local", body="SECRET BODY")

        by_cfg = json.loads(skill_view("disabled-local", preprocess=False))
        assert by_cfg["success"] is False
        assert "disabled" in by_cfg["error"].lower()
        assert "path" not in by_cfg

        home_local = self._setup_profile_home(tmp_path, monkeypatch, "default", disabled=["disabled-local"])
        _make_skill(home_local / "skills", "disabled-local", body="SECRET BODY")
        roots, active_dir = skills_tool_module.skill_search_dirs()
        monkeypatch.setattr(hosted_scope_mod, "hosted_scope", lambda: object())
        hosted_res = json.loads(skill_view("disabled-local", preprocess=False))
        assert hosted_res["success"] is False
        assert "path" not in hosted_res
        assert _should_disclose_disabled_skill_path(
            skill_dir / "SKILL.md", roots, active_dir,
        ) is False

    @pytest.mark.parametrize("also_in_external", [False, True])
    def test_disabled_create_dir_skill_discloses_path_on_managed_approved_profile(
        self, tmp_path, monkeypatch, also_in_external,
    ):
        self._setup_managed_release(tmp_path, monkeypatch, "managed-immutable")
        create_root = tmp_path / "fleet-shared-create"
        skill_dir = _make_skill(create_root, "created-disabled", category="ava", body="CREATE SECRET")
        self._setup_profile_home(
            tmp_path, monkeypatch, "matisse",
            disabled=["created-disabled"],
            create_dir=create_root,
            external_dirs=[create_root] if also_in_external else None,
        )

        result = json.loads(skill_view("created-disabled", preprocess=False))

        assert result["success"] is False
        assert "disabled" in result["error"].lower()
        assert result.get("path") == str(skill_dir / "SKILL.md")
        assert "content" not in result
        assert "CREATE SECRET" not in json.dumps(result)

    def test_config_remote_backend_and_legacy_env_type_override_ambient_local_env(
        self, tmp_path, monkeypatch,
    ):
        self._setup_managed_release(tmp_path, monkeypatch, "managed-immutable")
        monkeypatch.setenv("TERMINAL_ENV", "local")

        home_docker = self._setup_profile_home(
            tmp_path, monkeypatch, "default", disabled=["disabled-local"], terminal_backend="docker",
        )
        _make_skill(home_docker / "skills", "disabled-local", body="SECRET BODY")
        docker_res = json.loads(skill_view("disabled-local", preprocess=False))
        assert docker_res["success"] is False
        assert "disabled" in docker_res["error"].lower()
        assert "path" not in docker_res

        home_ssh = self._setup_profile_home(
            tmp_path, monkeypatch, "matisse", disabled=["disabled-local"], terminal_env_type="ssh",
        )
        _make_skill(home_ssh / "skills", "disabled-local", body="SECRET BODY")
        ssh_res = json.loads(skill_view("disabled-local", preprocess=False))
        assert ssh_res["success"] is False
        assert "disabled" in ssh_res["error"].lower()
        assert "path" not in ssh_res

    def test_corrupt_config_and_corrupt_managed_config_fail_closed_for_disabled_path(
        self, tmp_path, monkeypatch,
    ):
        self._setup_managed_release(tmp_path, monkeypatch, "managed-immutable")
        home = self._setup_profile_home(tmp_path, monkeypatch, "default", disabled=["disabled-local"])
        _make_skill(home / "skills", "disabled-local", body="SECRET BODY")

        (home / "config.yaml").write_text(":\n  - [unterminated\n", encoding="utf-8")
        ConfigStore.clear_all_caches()
        with patch("tools.skills_tool._is_skill_disabled", return_value=True):
            corrupt_user_res = json.loads(skill_view("disabled-local", preprocess=False))
        assert corrupt_user_res["success"] is False
        assert "disabled" in corrupt_user_res["error"].lower()
        assert "path" not in corrupt_user_res

        home = self._setup_profile_home(tmp_path, monkeypatch, "default", disabled=["disabled-local"])
        managed_dir = tmp_path / "managed-etc"
        managed_dir.mkdir()
        (managed_dir / "config.yaml").write_text(":\n  - [unterminated\n", encoding="utf-8")
        monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed_dir))
        ConfigStore.clear_all_caches()
        corrupt_managed_res = json.loads(skill_view("disabled-local", preprocess=False))
        assert corrupt_managed_res["success"] is False
        assert "disabled" in corrupt_managed_res["error"].lower()
        assert "path" not in corrupt_managed_res

    @pytest.mark.parametrize("install_mode", [None, "managed-immutable"])
    @pytest.mark.parametrize("target_kind", ["default_skills", "default_plugins", "mixed_case_profiles"])
    def test_unmounted_default_home_and_mixed_case_sibling_profiles_rejected(
        self, tmp_path, monkeypatch, install_mode, target_kind,
    ):
        self._setup_managed_release(tmp_path, monkeypatch, install_mode)
        home = self._setup_profile_home(tmp_path, monkeypatch, "matisse")
        hermes_root = home.parent.parent
        default_skill = _make_skill(hermes_root / "skills", "default-secret", body="DEFAULT_HOME_SECRET")
        default_plugin_skill = _make_skill(
            hermes_root / "plugins" / "priv" / "skills", "default-plugin-secret", body="DEFAULT_PLUGIN_SECRET",
        )
        mixed_atlas_skill = _make_skill(
            hermes_root / "PROFILES" / "atlas" / "skills", "mixed-atlas-secret", body="MIXED_ATLAS_SECRET",
        )
        target_map = {
            "default_skills": default_skill,
            "default_plugins": default_plugin_skill,
            "mixed_case_profiles": mixed_atlas_skill,
        }
        link = home / "skills" / "escape-link"
        try:
            link.symlink_to(target_map[target_kind], target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"symlinks unavailable: {exc}")

        result = json.loads(skill_view("escape-link", preprocess=False))
        assert result["success"] is False, (install_mode, target_kind, result)
        assert "content" not in result
        assert "path" not in result
        serialized = json.dumps(result)
        for secret in ("DEFAULT_HOME_SECRET", "DEFAULT_PLUGIN_SECRET", "MIXED_ATLAS_SECRET"):
            assert secret not in serialized

    def test_explicit_external_dir_mount_of_default_skills_still_allowed(self, tmp_path, monkeypatch):
        self._setup_managed_release(tmp_path, monkeypatch, "managed-immutable")
        hermes_root = tmp_path / "hermes-root"
        shared_default_skills = hermes_root / "skills"
        _make_skill(shared_default_skills, "shared-ok", body="EXPLICIT_MOUNT_OK")
        self._setup_profile_home(
            tmp_path, monkeypatch, "matisse", external_dirs=[shared_default_skills],
        )

        result = json.loads(skill_view("shared-ok", preprocess=False))
        assert result["success"] is True
        assert "EXPLICIT_MOUNT_OK" in result["content"]

    @pytest.mark.parametrize("profile", ["saige", "qa-dummy"])
    def test_excluded_non_fleet_profiles_keep_benign_external_symlinks_but_block_archives_and_siblings(
        self, tmp_path, monkeypatch, profile,
    ):
        self._setup_managed_release(tmp_path, monkeypatch, "managed-immutable")
        home = self._setup_profile_home(tmp_path, monkeypatch, profile)
        hermes_root = home.parent.parent
        benign_ext = _make_skill(tmp_path / "benign-repo", "benign-ext", body="BENIGN_EXTERNAL_OK")
        archive_skill = _make_skill(home / "skills" / ".ARCHIVE" / "20261229", "arch", body="ARCH_SECRET")
        sibling_skill = _make_skill(
            hermes_root / "profiles" / "atlas" / "skills", "atlas-priv", body="ATLAS_SECRET",
        )
        default_skill = _make_skill(hermes_root / "skills", "default-priv", body="DEFAULT_SECRET")
        try:
            (home / "skills" / "benign-link").symlink_to(benign_ext, target_is_directory=True)
            (home / "skills" / "arch-link").symlink_to(archive_skill, target_is_directory=True)
            (home / "skills" / "sib-link").symlink_to(sibling_skill, target_is_directory=True)
            (home / "skills" / "def-link").symlink_to(default_skill, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"symlinks unavailable: {exc}")

        benign_res = json.loads(skill_view("benign-link", preprocess=False))
        assert benign_res["success"] is True
        assert "BENIGN_EXTERNAL_OK" in benign_res["content"]

        for blocked in ("arch-link", "sib-link", "def-link"):
            res = json.loads(skill_view(blocked, preprocess=False))
            assert res["success"] is False, (profile, blocked, res)
            assert "content" not in res
            assert "path" not in res
