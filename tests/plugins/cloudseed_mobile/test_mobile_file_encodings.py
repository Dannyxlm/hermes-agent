"""Mobile service data and thumbnail sidecars accept UTF-8 with or without a BOM."""
import codecs
import json

import pytest

from plugins.cloudseed_mobile import dannyos_bridge, workspace_files
from plugins.cloudseed_mobile.image_probe import ImageHeaderInfo


@pytest.fixture(params=[b"", codecs.BOM_UTF8], ids=["plain", "bom"])
def prefix(request):
    return request.param


def test_first_service_setting_survives_editor_save(tmp_path, prefix):
    path = tmp_path / "service.env"
    path.write_bytes(prefix + 'LABEL="café"\r\nOTHER=value\r\n'.encode())
    assert dannyos_bridge._read_env_key_from_file(path, "LABEL") == "café"


def test_coarse_status_survives_editor_save(tmp_path, prefix):
    data = {"address": {"city": "Montréal", "street": "omit"}, "coordinates": {"latitude": 0}}
    (tmp_path / "current-location.json").write_bytes(prefix + json.dumps(data, ensure_ascii=False).encode())
    result = dannyos_bridge.location_status(data_root=tmp_path)
    assert result["has_location"]
    assert result["coarse_display"] == "Montréal"
    assert "omit" not in json.dumps(result) and "coordinates" not in result


def test_thumbnail_header_round_trip_with_optional_read_prefix(tmp_path, prefix):
    path = tmp_path / "thumb.meta.json"
    info = ImageHeaderInfo(123, 45, True, frame_count=2, avg_color="#123456", frames_probed=True)
    workspace_files._write_thumb_meta(path, info)
    original = path.read_bytes()
    assert not original.startswith(codecs.BOM_UTF8)
    path.write_bytes(prefix + original)
    assert workspace_files._read_thumb_meta(path) == info
