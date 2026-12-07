from __future__ import annotations

import io
import json
from urllib.error import HTTPError

import pytest

from plugins.cloudseed_mobile import dannyos_bridge as bridge


class _FakeResp:
    def __init__(self, body: dict):
        self._raw = json.dumps(body).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeOpener:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[tuple[str, str, dict | None]] = []

    def open(self, req, timeout=None):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        self.calls.append((req.get_method(), req.full_url, body))
        return self._handler(req.get_method(), req.full_url, body)


TASK_UUID = "11111111-1111-4111-8111-111111111111"


def test_patch_task_reads_revision_and_updates_status():
    def handler(method, url, body):
        if method == "GET":
            return _FakeResp({"success": True, "data": {"id": TASK_UUID, "status": "pending", "updated_at": "2026-12-07T05:00:00Z"}})
        assert method == "PATCH"
        assert body["status"] == "done"
        assert body["expected_updated_at"] == "2026-12-07T05:00:00Z"
        assert body["source"] == "ava_ios"
        return _FakeResp({"success": True, "data": {"id": TASK_UUID, "status": "done", "updated_at": "2026-12-07T05:01:00Z"}})

    opener = _FakeOpener(handler)
    res = bridge.patch_task(TASK_UUID, status="done", opener=opener, base_url="http://127.0.0.1:3000")
    assert res["ok"] is True
    assert res["task"]["status"] == "done"
    assert len(opener.calls) == 2


def test_patch_task_snooze_and_clear_due_date():
    seen: list[dict] = []

    def handler(method, url, body):
        if method == "GET":
            return _FakeResp({"success": True, "data": {"id": TASK_UUID, "updated_at": "rev-1"}})
        seen.append(body)
        return _FakeResp({"success": True, "data": {"id": TASK_UUID, "due_date": body.get("due_date")}})

    opener = _FakeOpener(handler)
    r1 = bridge.patch_task(TASK_UUID, due_date="2026-12-14", opener=opener, base_url="http://127.0.0.1:3000")
    assert r1["task"]["due_date"] == "2026-12-14"
    r2 = bridge.patch_task(TASK_UUID, due_date="", opener=opener, base_url="http://127.0.0.1:3000")
    assert r2["task"]["due_date"] is None
    assert seen[0]["due_date"] == "2026-12-14"
    assert seen[1]["due_date"] is None


@pytest.mark.parametrize("bad_id", ["", "../etc/passwd", "not-a-uuid", "11111111", None])
def test_rejects_invalid_task_id(bad_id):
    with pytest.raises(bridge.DannyOSBridgeError) as exc:
        bridge.patch_task(bad_id, status="done")
    assert exc.value.status_code == 400


def test_rejects_invalid_status_or_date_or_empty():
    with pytest.raises(bridge.DannyOSBridgeError):
        bridge.patch_task(TASK_UUID, status="deleted")
    with pytest.raises(bridge.DannyOSBridgeError):
        bridge.patch_task(TASK_UUID, due_date="2026-02-30")
    with pytest.raises(bridge.DannyOSBridgeError):
        bridge.patch_task(TASK_UUID)


def test_maps_404_and_409_cleanly():
    def not_found(method, url, body):
        raise HTTPError(url, 404, "Not Found", {}, io.BytesIO(b"{\"error\":\"missing\"}"))

    with pytest.raises(bridge.DannyOSBridgeError) as exc404:
        bridge.patch_task(TASK_UUID, status="done", opener=_FakeOpener(not_found), base_url="http://127.0.0.1:3000")
    assert exc404.value.status_code == 404

    def conflict(method, url, body):
        if method == "GET":
            return _FakeResp({"success": True, "data": {"id": TASK_UUID, "updated_at": "rev-1"}})
        raise HTTPError(url, 409, "Conflict", {}, io.BytesIO(b"{\"error\":\"stale\"}"))

    with pytest.raises(bridge.DannyOSBridgeError) as exc409:
        bridge.patch_task(TASK_UUID, status="done", opener=_FakeOpener(conflict), base_url="http://127.0.0.1:3000")
    assert exc409.value.status_code == 409
