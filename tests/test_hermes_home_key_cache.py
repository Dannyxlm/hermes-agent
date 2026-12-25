"""Tests for the remembered results in `hermes_home_key`.

`Path.resolve()` is a filesystem call. `hermes_home_key` sits under
`ToolRegistry.current_scope_key()`, which runs on every registry lookup, so
before the results were remembered the registry paid a syscall per lookup.

The value this returns must not change, so most of these tests compare
against the plain uncached calculation.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import hermes_constants as hc


def _uncached(path=None) -> str:
    """The calculation as it was before results were remembered."""
    candidate = Path(path) if path is not None else hc.get_hermes_home()
    return os.path.normcase(str(candidate.expanduser().resolve(strict=False)))


@pytest.fixture(autouse=True)
def _clear_cache():
    hc.reset_hermes_home_key_cache()
    yield
    hc.reset_hermes_home_key_cache()


class TestSameAnswerAsBefore:
    """Remembering a result must not change what comes back."""

    @pytest.mark.parametrize("case", ["real", "missing", "trailing_sep", "dot_dot"])
    def test_matches_the_uncached_calculation(self, tmp_path, case):
        (tmp_path / "real").mkdir()
        target = {
            "real": str(tmp_path / "real"),
            "missing": str(tmp_path / "not_there"),
            "trailing_sep": str(tmp_path / "real") + os.sep,
            "dot_dot": str(tmp_path / "real" / ".." / "real"),
        }[case]
        assert hc.hermes_home_key(target) == _uncached(target)

    def test_matches_for_the_default_home(self):
        assert hc.hermes_home_key() == _uncached()

    def test_matches_for_a_tilde_path(self):
        assert hc.hermes_home_key("~") == _uncached("~")

    def test_accepts_a_path_object(self, tmp_path):
        (tmp_path / "real").mkdir()
        assert hc.hermes_home_key(tmp_path / "real") == _uncached(tmp_path / "real")



class TestWhatGetsRemembered:

    def test_a_missing_path_is_not_remembered(self, tmp_path):
        # The answer can change once the directory is created, for example
        # when part of the path turns out to be a link, so it must not stick.
        hc.hermes_home_key(str(tmp_path / "not_there"))
        assert hc._HOME_KEY_CACHE == {}

    def test_a_path_created_later_picks_up_the_real_answer(self, tmp_path):
        later = tmp_path / "later"
        before = hc.hermes_home_key(str(later))
        later.mkdir()
        after = hc.hermes_home_key(str(later))
        assert after == _uncached(str(later))
        assert hc._HOME_KEY_CACHE == {str(later): after}
        # On a plain directory both answers agree anyway. The point is that
        # the first one was never stored.
        assert before == after




class TestHomeChanges:
    def test_pointing_hermes_home_somewhere_else_gives_a_new_key(
        self, tmp_path, monkeypatch,
    ):
        # A different home is a different input path, so it lands on its own
        # entry rather than reusing the first one.
        first = tmp_path / "home_one"
        second = tmp_path / "home_two"
        first.mkdir()
        second.mkdir()

        monkeypatch.setenv("HERMES_HOME", str(first))
        key_one = hc.hermes_home_key()
        monkeypatch.setenv("HERMES_HOME", str(second))
        key_two = hc.hermes_home_key()

        assert key_one != key_two
        assert key_one == _uncached(str(first))
        assert key_two == _uncached(str(second))


class TestSymlinks:
    def test_a_link_resolves_to_its_target(self, tmp_path):
        target = tmp_path / "target"
        target.mkdir()
        link = tmp_path / "link"
        try:
            link.symlink_to(target, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("this platform or account cannot create symlinks")
        assert hc.hermes_home_key(str(link)) == _uncached(str(link))
        assert hc.hermes_home_key(str(link)) == hc.hermes_home_key(str(target))


class TestRegistryLookupsDoNotHitTheDisk:
    def test_scope_key_resolves_the_path_once(self, monkeypatch):
        # The reason this cache exists. ToolRegistry.current_scope_key() runs
        # on every registry lookup, so it must not resolve the home path on
        # the filesystem every time.
        from tools.registry import registry

        calls = {"n": 0}
        real_resolve = Path.resolve

        def counting_resolve(self, *a, **kw):
            calls["n"] += 1
            return real_resolve(self, *a, **kw)

        monkeypatch.setattr(Path, "resolve", counting_resolve)

        registry.current_scope_key()
        after_first = calls["n"]
        for _ in range(50):
            registry.current_scope_key()

        assert calls["n"] == after_first, (
            f"current_scope_key resolved the path on the filesystem "
            f"{calls['n'] - after_first} extra times across 50 calls"
        )


class TestResolvedHome:
    """``resolved_hermes_home``: the same remembering, with the path's own casing."""

    @pytest.fixture
    def resolves(self, monkeypatch):
        """The paths ``Path.resolve`` was asked for."""
        asked, real_resolve = [], Path.resolve

        def counting_resolve(self, *a, **kw):
            asked.append(str(self))
            return real_resolve(self, *a, **kw)
        monkeypatch.setattr(Path, "resolve", counting_resolve)
        return asked

    @pytest.fixture
    def fleet(self, tmp_path, monkeypatch):
        """``(root, profile home)`` with the named profile active."""
        root = tmp_path / "Mixed" / ".hermes"
        home = root / "profiles" / "work"
        home.mkdir(parents=True)
        monkeypatch.setenv("HERMES_HOME", str(home))
        return root, home

    def test_an_existing_home_is_resolved_once_and_keeps_its_casing(self, tmp_path, resolves):
        home = tmp_path / "MixedCase"
        home.mkdir()
        first = hc.resolved_hermes_home(home)
        assert first == hc.resolved_hermes_home(str(home)) and first.name == "MixedCase"
        assert resolves == [str(home)]

    def test_a_missing_home_or_a_relative_one_is_not_remembered(self, tmp_path, monkeypatch):
        later, target = tmp_path / "later", tmp_path / "target"
        target.mkdir()
        assert hc.resolved_hermes_home(later) == later.resolve()
        later.symlink_to(target, target_is_directory=True)
        assert hc.resolved_hermes_home(later) == target.resolve()
        for cwd in (tmp_path, target):
            monkeypatch.chdir(cwd)
            assert hc.resolved_hermes_home(".") == cwd.resolve()

    def test_reset_forgets_a_home_that_moved(self, tmp_path):
        one, two, link = tmp_path / "one", tmp_path / "two", tmp_path / "link"
        one.mkdir()
        two.mkdir()
        link.symlink_to(one, target_is_directory=True)
        assert hc.resolved_hermes_home(link) == one.resolve()
        link.unlink()
        link.symlink_to(two, target_is_directory=True)
        hc.reset_hermes_home_key_cache()
        assert hc.resolved_hermes_home(link) == two.resolve()

    def test_log_records_profile_names_and_the_pause_check_stop_resolving(self, fleet, resolves):
        import logging

        import hermes_logging  # installs the record factory
        from agent import estop
        from hermes_cli.profiles import get_active_profile_name

        root, home = fleet

        def everything():
            record = logging.getLogger("t").makeRecord("t", logging.INFO, "f", 1, "m", (), None)
            return (record.hermes_home, get_active_profile_name(), hc.profile_name_for_home(home),
                    hc.profile_name_for_home(root), estop._candidate_sentinel_paths())
        first = everything()
        asked = len(resolves)
        assert [everything() for _ in range(5)] == [first] * 5
        assert resolves[asked:] == []
        assert first[0] == str(home.resolve()) and first[2:4] == ("work", "default")
        assert first[4] == [home / "ESTOP", root / "ESTOP"]

    def test_the_pause_check_lists_a_linked_root_once_and_takes_paths_it_cannot_resolve(self, tmp_path, monkeypatch):
        from agent import estop

        root, link = tmp_path / "root", tmp_path / "link"
        root.mkdir()
        link.symlink_to(root, target_is_directory=True)
        monkeypatch.setattr(estop, "_hermes_home", lambda: root)
        monkeypatch.setattr(estop, "_canonical_root", lambda: link)
        assert estop._candidate_sentinel_paths() == [root / "ESTOP"]

        class Unresolvable:
            def __truediv__(self, name):
                return f"double/{name}"
        monkeypatch.setattr(estop, "_canonical_root", Unresolvable)
        assert estop._candidate_sentinel_paths() == [root / "ESTOP", "double/ESTOP"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
