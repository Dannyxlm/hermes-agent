"""The default gateway's ``gateway_state.json`` survives a publication for another home.

One gateway process serves every profile and publishes one lifecycle record. When a publication
in that process resolves another home's ``gateway_state.json`` (a host or helper mirroring a
profile into ``HERMES_HOME`` while it runs), the next default publication must keep the merged
record. It must not rebuild it from defaults. Field symptom: while Telegram delivered, the default
file read ``gateway_state: starting`` with only ``api_server``, and profile files carried the
default gateway's pid.
"""

import pytest

import hermes_constants
from gateway import status


@pytest.fixture
def homes(tmp_path, monkeypatch):
    launch = tmp_path / "launch"
    sibling = launch / "profiles" / "sibling"
    sibling.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch))
    monkeypatch.setattr(hermes_constants, "_PINNED_PROCESS_HERMES_HOME", None)
    return launch, sibling


def _publish_running_gateway() -> None:
    assert status.write_runtime_status(gateway_state="running")
    status.publish_runtime_status(platform="telegram", platform_state="connected")
    assert status.flush_runtime_status()


def _assert_default_record_kept(launch) -> None:
    record = status.read_runtime_status(launch / "gateway_state.json")
    assert record is not None
    assert record["gateway_state"] == "running"
    assert record["platforms"]["telegram"]["state"] == "connected"
    assert record["platforms"]["api_server"]["state"] == "connected"


def test_pinned_gateway_lifecycle_write_during_mirror_keeps_default_record(homes, monkeypatch):
    """A multiplexing gateway pins its launch home. A lifecycle write made while another home is
    mirrored into the env (``parked_profiles``, the shutdown watchdog) is still the gateway's own,
    so it neither lands in the sibling's file nor resets the default record."""
    launch, sibling = homes
    hermes_constants.pin_process_hermes_home(launch)
    _publish_running_gateway()

    with monkeypatch.context() as mirror:
        mirror.setenv("HERMES_HOME", str(sibling))
        assert status.write_runtime_status(parked_profiles={})
    status.publish_runtime_status(platform="api_server", platform_state="connected")
    assert status.flush_runtime_status()

    _assert_default_record_kept(launch)
    assert not (sibling / "gateway_state.json").exists()


def test_unpinned_publication_for_another_home_keeps_default_record(homes, monkeypatch):
    """Without a pin, a mirrored env does name another home and that home gets its write. Coming
    back to the default home must still continue the default record, not rebuild it from defaults."""
    launch, sibling = homes
    _publish_running_gateway()

    with monkeypatch.context() as mirror:
        mirror.setenv("HERMES_HOME", str(sibling))
        status.publish_runtime_status(active_agents=1)
        assert status.flush_runtime_status()
    status.publish_runtime_status(platform="api_server", platform_state="connected")
    assert status.flush_runtime_status()

    _assert_default_record_kept(launch)
