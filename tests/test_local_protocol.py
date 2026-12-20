"""MOVA Local mode at the library level: no Home Assistant needed, one fake add-on per test.

EC scores come from the design (§ Edge cases): the silent 4.66 is EC-P10 (seen), add-on down with a cloud
fallback is EC-P6 +2 = 8, add-on 503/restart is EC-P5-7.
"""

from __future__ import annotations

import base64
import json
import logging
import zlib

import pytest

from custom_components.dreame_vacuum.dreame import protocol as P
from custom_components.dreame_vacuum.dreame.exceptions import DeviceException
from custom_components.dreame_vacuum.dreame.protocol import DreameVacuumProtocol
from custom_components.dreame_vacuum.dreame.types import DreameVacuumProperty as DP

from tests.conftest import HOST, MAC

CLEANING_PROGRESS = (4, 66)


def relayed_keys(addon):
    return [k for method, keys in addon.relayed if method == "get_properties" for k in keys]


# ---- login and discovery ----------------------------------------------------------------------------------
def test_local_login_and_discovery(addon, net_guard):
    proto = DreameVacuumProtocol(local_server=(HOST, addon.api_port))
    assert proto.cloud.local_server and proto.device is None
    assert proto.cloud.login() is True
    devices = proto.cloud.get_devices()["page"]["records"]
    assert [d["mac"] for d in devices] == [MAC]
    assert proto.cloud.get_info(MAC) == (" ", f"{HOST}:{addon.mqtt_port}")
    proto.disconnect()
    assert net_guard.hosts == {HOST} and not net_guard.violations


# ---- first refresh and the silent 4.66 (EC-P10) -----------------------------------------------------------
def test_first_refresh_docked_and_only_the_configured_host(make_device, addon, net_guard, caplog):
    caplog.set_level(logging.WARNING)
    dev = make_device()
    dev.update()
    assert dev.available and len(dev.data) > 100
    assert dev.status.state is not None
    for _ in range(2):  # polls
        dev.update()
    assert dev.available
    dev.disconnect()
    assert addon.mqtt_connects >= 1 and addon.mqtt_subscribes  # the broker was reached too
    assert net_guard.hosts == {HOST}, net_guard.hosts
    assert not net_guard.violations


def test_silent_4_66_first_refresh_completes_and_never_asked(make_device, addon, caplog):
    addon.silent = {CLEANING_PROGRESS}  # the add-on would hang if it were asked
    caplog.set_level(logging.INFO)
    dev = make_device()
    dev.update()
    dev.update()
    assert dev.available
    assert CLEANING_PROGRESS not in relayed_keys(addon)  # known silent: left out from the start
    assert DP.CLEANING_PROGRESS_INFO.value not in dev.data  # the entity stays unknown
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING and "Failed to execute" in r.message]


def test_second_silent_property_is_bisected_and_only_it_is_marked(make_device, addon):
    dev = make_device()
    dev.update()  # learn which keys the device really reads
    reads = {k for k in relayed_keys(addon) if k != CLEANING_PROGRESS}
    victim = sorted(reads)[len(reads) // 2]
    addon.silent = {CLEANING_PROGRESS, victim}
    addon.relayed.clear()
    dev2 = make_device()
    dev2.update()
    assert dev2.available
    assert dev2._silent.keys == {CLEANING_PROGRESS, victim}  # nothing else was marked
    assert addon.silent_hits < 8  # found by splitting the batch, not by asking one at a time


def test_silent_property_is_left_out_of_the_next_update_B1(make_device, addon):
    """B1: after one property is found silent, a later update makes no split and no hanging call."""
    dev = make_device()
    dev.update()
    addon.relayed.clear()
    dev.update()  # a normal poll: the keys that are read every time
    polled = sorted({k for k in relayed_keys(addon) if k != CLEANING_PROGRESS})
    assert len(polled) > 3
    victim = polled[len(polled) // 2]
    addon.silent = {CLEANING_PROGRESS, victim}
    dev2 = make_device()
    dev2.update()  # first update finds it
    assert victim in dev2._silent.keys
    addon.silent_hits, addon.relayed[:] = 0, []
    dev2.update()  # the next poll leaves it out: no split, no hanging call
    assert victim not in relayed_keys(addon)
    assert addon.silent_hits == 0


def test_dead_robot_read_fails_fast_and_marks_nothing_B2(make_device, addon):
    """B2: nothing answers -> None within 3 relay calls, protocol disconnected, nothing marked silent."""
    dev = make_device()
    dev.update()
    addon.all_silent = True
    addon.relayed.clear()
    batch = [{"did": "x", "siid": s, "piid": p} for s, p in sorted(dev._silent._protocol and
             {k for k in addon.fx["props"] if k != CLEANING_PROGRESS})[:12]]
    dev._silent.begin()  # the start of a new update, as device.update does
    assert dev._silent.read(batch) is None
    assert len(addon.relayed) <= 3, addon.relayed
    assert dev._protocol._connected is False
    assert dev._silent.keys == {CLEANING_PROGRESS}


# ---- failures the add-on reports: never mistaken for a silent property ------------------------------------
def test_nothing_answers_means_unavailable_not_silent(make_device, addon):
    addon.all_silent = True
    dev = make_device()
    with pytest.raises(DeviceException):
        dev.update()
    assert dev._silent.keys == {CLEANING_PROGRESS}  # no false marking


@pytest.mark.parametrize("state", ["offline", "error"])
def test_robot_offline_or_error_is_unavailable_not_silent(make_device, addon, state):
    addon.robot_state = state
    dev = make_device()
    with pytest.raises(DeviceException):
        dev.update()
    assert dev._silent.keys == {CLEANING_PROGRESS}


def test_503_robot_not_seen_yet_fails_login_and_keeps_the_status(addon):
    addon.not_seen = True
    proto = DreameVacuumProtocol(local_server=(HOST, addon.api_port))
    assert proto.cloud.login() is False
    assert proto.cloud.last_status == 503  # the config flow maps this to "no_robot_yet"
    proto.disconnect()


# ---- add-on gone: no fallback to any other host (EC-P6 +2 = 8) -----------------------------------------------
def test_addon_stopped_from_the_start_reaches_nothing_else(make_device, addon, net_guard):
    port = addon.api_port
    addon.stop()
    dev = make_device(port)
    with pytest.raises(DeviceException):
        dev.update()
    assert net_guard.hosts <= {HOST}, net_guard.hosts
    assert not net_guard.violations


def test_addon_stopped_mid_run_then_started_recovers_without_other_hosts(make_device, addon, net_guard):
    dev = make_device()
    dev.update()
    addon.stop()
    for _ in range(2):
        try:
            dev.update()
        except DeviceException:
            pass
    addon.start()  # same ports
    for _ in range(8):  # the library fails a few polls before it reconnects
        try:
            dev.update()
        except DeviceException:
            continue
        if dev.available:
            break
    assert dev.available
    assert net_guard.hosts <= {HOST} and not net_guard.violations


# ---- certificates: a chain from another address is not trusted in local mode (A3) ----------------------------
def _http_to(proto, host, port):
    proto._strings = json.loads(zlib.decompress(base64.b64decode(P.DREAME_STRINGS), zlib.MAX_WBITS | 32))
    return proto._http("POST", f"https://{host}:{port}/x", {"Content-Type": "application/json"}, "{}", 5)


def test_other_address_with_valid_test_chain_is_refused_in_local_mode(addon, pki, net_guard):
    from tests.fake_addon.server import FakeAddon

    other = FakeAddon("127.0.0.2", cert=pki[1])
    other.start()
    try:
        proto = DreameVacuumProtocol(local_server=(HOST, addon.api_port)).cloud
        with pytest.raises(ConnectionRefusedError):
            _http_to(proto, "127.0.0.2", other.api_port)
        assert "127.0.0.2" not in net_guard.hosts  # refused before any socket
    finally:
        other.stop()


def test_test_chain_is_not_trusted_in_cloud_mode(addon, pki):
    """Cloud mode verifies against the public store, so the private test chain fails there."""
    from tests.fake_addon.server import FakeAddon

    other = FakeAddon("127.0.0.2", cert=pki[1])
    other.start()
    try:
        cloud = P.DreameVacuumDreameHomeCloudProtocol("u", "p", "dreame", "us", None, None)
        with pytest.raises(ConnectionError, match="certificate verify failed"):
            _http_to(cloud, "127.0.0.2", other.api_port)
    finally:
        other.stop()


def test_cloud_mode_is_still_the_plain_cloud_protocol():
    proto = DreameVacuumProtocol(None, None, "u", "p", "us", True, "dreame", None, None)
    assert type(proto.cloud) is P.DreameVacuumDreameHomeCloudProtocol
    assert proto.cloud.local_server is False and proto.local_server is False
    assert proto.cloud._trust_private_ca("127.0.0.1") is False
    proto.cloud._check_host("anything.example")  # no restriction in cloud mode


# ---- obstacle photo: a plain JPEG from the add-on is returned as-is ------------------------------------------
def test_plain_jpeg_obstacle_photo_returned_unchanged(addon):
    from custom_components.dreame_vacuum.dreame.map import DreameMapVacuumMapManager
    from tests.fake_addon.server import FIXTURES

    jpeg = (FIXTURES / "photo_synthetic.jpg").read_bytes()
    assert jpeg[:3] == b"\xff\xd8\xff"
    addon.photo = jpeg
    proto = DreameVacuumProtocol(local_server=(HOST, addon.api_port))
    assert proto.cloud.login() and proto.cloud.get_info(MAC) != (None, None)

    class Obstacle:
        file_name, picture_status = "obstacle/pic1", None

    class MapData:
        obstacles = {"1": Obstacle()}

    class Cap:
        local_storage = True

    manager = DreameMapVacuumMapManager.__new__(DreameMapVacuumMapManager)
    manager._protocol, manager._capability = proto, Cap()
    image, obstacle = manager.get_obstacle_image(MapData(), 1)
    assert image == jpeg and obstacle is MapData.obstacles["1"]
    proto.disconnect()
