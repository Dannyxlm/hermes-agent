"""The read-only picker can reuse provider names but never a pool's availability."""
import json

import pytest

from hermes_cli import auth, model_switch_providers as catalog


def _scan(*, refresh=False, read_only=True):
    return catalog._PickerBuild(
        current_provider="", current_base_url="", current_model="", max_models=None,
        for_picker=True, force_fresh_nous_tier=False, probe_custom_providers=False,
        probe_current_custom_provider=True, refresh=refresh, excluded=set(), curated={},
        non_blocking_catalogs=read_only,
    )


@pytest.fixture
def store(monkeypatch, tmp_path):
    path = tmp_path / "auth.json"
    path.write_text(json.dumps({"providers": {"first": {"flag": "private-marker"}},
                                "credential_pool": {"second": [{"id": "private-marker"}]}}))
    monkeypatch.setattr(auth, "_auth_file_path", lambda: path)
    monkeypatch.setattr("utils.mtime_is_racy", lambda stamp: False)
    original = auth._load_auth_store
    reads = []

    def read(*args, **kwargs):
        reads.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(auth, "_load_auth_store", read)
    return path, reads


def test_names_only_index_rechecks_pool_and_replacement(store, monkeypatch):
    path, reads = store
    scan = _scan()
    assert catalog._auth_store_has_provider("missing", "first", picker=scan)
    assert not catalog._auth_store_has_provider("second", picker=scan)
    available = iter([True, False])
    monkeypatch.setattr(catalog, "_credential_pool_is_usable", lambda slug, **kw: next(available))
    assert catalog._raw_pool_usable("second", for_picker=True, picker=scan)
    assert not catalog._raw_pool_usable("second", for_picker=True, picker=scan)
    assert len(reads) == 1
    assert "private-marker" not in repr(vars(scan))
    replacement = path.with_suffix(".next")
    replacement.write_text(json.dumps({"providers": {"third": {}}}))
    replacement.replace(path)
    assert catalog._auth_store_has_provider("third", picker=scan)
    assert not catalog._auth_store_has_provider("first", picker=scan)
    assert not catalog._raw_pool_usable("second", for_picker=True, picker=scan)
    assert len(reads) == 2
    assert catalog._auth_store_has_provider("third", picker=_scan())
    assert len(reads) == 3


@pytest.mark.parametrize("mode", ["refresh", "blocking", "recent"])
def test_direct_reads_for_refresh_blocking_or_recent_store(store, monkeypatch, mode):
    _, reads = store
    if mode == "recent":
        monkeypatch.setattr("utils.mtime_is_racy", lambda stamp: True)
    scan = _scan(refresh=mode == "refresh", read_only=mode != "blocking")
    assert catalog._auth_store_has_provider("first", picker=scan)
    assert catalog._auth_store_has_provider("first", picker=scan)
    assert len(reads) == 2


def test_profile_switch_and_transient_store_error_do_not_reuse_names(store, monkeypatch):
    path, _ = store
    scan = _scan()
    assert catalog._auth_store_has_provider("first", picker=scan)
    other = path.with_name("other.json")
    other.write_text(json.dumps({"providers": {"other": {}}}))
    monkeypatch.setattr(auth, "_auth_file_path", lambda: other)
    assert not catalog._auth_store_has_provider("first", picker=scan)
    assert catalog._auth_store_has_provider("other", picker=scan)

    def fail(*args, **kwargs):
        raise OSError("temporary")

    monkeypatch.setattr(auth, "_auth_file_path", lambda: path)
    with monkeypatch.context() as m:
        m.setattr(auth, "_load_auth_store", fail)
        assert not catalog._auth_store_has_provider("first", picker=scan)
    assert catalog._auth_store_has_provider("first", picker=scan)
