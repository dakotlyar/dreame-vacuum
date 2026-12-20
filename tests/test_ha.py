"""Home Assistant side of MOVA Local mode: config flow, reconfigure, setup retry, frontend, diagnostics.

Uses pytest-homeassistant-custom-component and the fake add-on. The real vendor cloud is never reachable:
net_guard fails any lookup or connection that is not to the configured host.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT

CONF_TYPE = "configuration_type"
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.dreame_vacuum import async_setup
from custom_components.dreame_vacuum.const import DOMAIN
from custom_components.dreame_vacuum.diagnostics import async_get_config_entry_diagnostics

from tests.conftest import HOST, MAC

UNIQUE_ID = "aa:bb:cc:00:00:01"


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations, net_guard):
    """Load custom_components/ and watch every host the integration touches."""


def local_entry(addon, **extra):
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=UNIQUE_ID,
        title="Test Robot",
        data={
            "name": "Test Robot", "host": f"{HOST}:{addon.mqtt_port}", "token": " ", "mac": MAC, "did": "-1000000001",
            "account_type": "mova_local", "local_server_host": HOST, "local_server_port": addon.api_port, **extra,
        },
        options={"notify": [], "prefer_cloud": True},
    )


async def unload_all(hass):
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


# ---- new setup: host only, no account -------------------------------------------------------------------------
async def test_new_flow_host_only_creates_entry_without_credentials(hass, addon, net_guard):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_TYPE: "mova_local"})
    assert result["step_id"] == "mova_local"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST, CONF_PORT: addon.api_port}
    )
    assert result["step_id"] == "options", result
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_NAME: "Test Robot", "notify": []})
    assert result["type"] == "create_entry", result
    data = result["data"]
    assert data["account_type"] == "mova_local"
    assert (data["local_server_host"], data["local_server_port"]) == (HOST, addon.api_port)
    assert not {"username", "password", "country", "auth_key"} & set(data)
    await hass.async_block_till_done()
    await unload_all(hass)
    assert not net_guard.violations


async def test_flow_503_shows_no_robot_yet_and_stopped_addon_cannot_connect(hass, addon):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_TYPE: "mova_local"})
    addon.not_seen = True
    r1 = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_HOST: HOST, CONF_PORT: addon.api_port})
    assert (r1["step_id"], r1["errors"]) == ("mova_local", {"base": "no_robot_yet"})
    addon.not_seen = False
    port = addon.api_port
    addon.stop()
    r2 = await hass.config_entries.flow.async_configure(r1["flow_id"], {CONF_HOST: HOST, CONF_PORT: port})
    assert (r2["step_id"], r2["errors"]) == ("mova_local", {"base": "cannot_connect"})


async def test_unsupported_robot_returns_to_the_local_form_with_the_error_S1(hass, addon):
    """S1: a local flow that cannot go on goes back to the mova_local form, not to an account step.

    (The connect step itself makes no call in local mode - the login already proved the server - so the
    reachable failures are the ones before it: no supported robot, or a model the integration lacks.)"""
    addon.model = "dreame.vacuum.unknown1"
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_TYPE: "mova_local"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST, CONF_PORT: addon.api_port}
    )
    assert (result["type"], result["step_id"], result["errors"]) == ("form", "mova_local", {"base": "no_devices"})


# ---- A8: reconfigure an existing cloud entry (EC-P7: the switch of the live entry) -----------------------------------
async def _old_style_entry(hass, addon):
    """What the live entry looks like before the switch: a dreame cloud entry with its entities registered."""
    # Learn the unique ids the integration really builds, from a throwaway local entry
    probe = local_entry(addon)
    probe.add_to_hass(hass)
    assert await hass.config_entries.async_setup(probe.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    ids = {(e.domain, e.unique_id) for e in er.async_entries_for_config_entry(registry, probe.entry_id)}
    assert len(ids) > 20
    await unload_all(hass)
    await hass.config_entries.async_remove(probe.entry_id)
    await hass.async_block_till_done()
    old = MockConfigEntry(
        domain=DOMAIN, unique_id=UNIQUE_ID, title="Test Robot", version=1,
        data={"name": "Test Robot", "host": "fake.host", "token": " ", "username": "someone@example.com",
              "password": "x", "country": "us", "mac": MAC, "did": "-1000000001", "auth_key": None,
              "account_type": "dreame"},
        options={"notify": [], "prefer_cloud": False},
    )
    old.add_to_hass(hass)
    for domain, unique_id in sorted(ids):
        registry.async_get_or_create(domain, DOMAIN, unique_id, config_entry=old, suggested_object_id=f"old_{abs(hash(unique_id)) % 10**6}")
    return old, {(e.entity_id, e.domain, e.unique_id) for e in er.async_entries_for_config_entry(registry, old.entry_id)}


async def test_reconfigure_keeps_entry_and_every_entity_unique_id_A8(hass, addon, net_guard):
    old, before = await _old_style_entry(hass, addon)
    entry_id = old.entry_id
    result = await old.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST, CONF_PORT: addon.api_port}
    )
    assert (result["type"], result["reason"]) == ("abort", "reconfigure_successful"), result
    await hass.async_block_till_done()
    entry = hass.config_entries.async_get_entry(entry_id)
    assert entry.entry_id == entry_id and entry.unique_id == UNIQUE_ID  # same entry, same unique id
    assert entry.data["account_type"] == "mova_local" and entry.data["local_server_host"] == HOST
    assert entry.data["username"] == "someone@example.com"  # kept so -local.2 can be rolled back to
    assert entry.state is ConfigEntryState.LOADED
    registry = er.async_get(hass)
    after = {(e.entity_id, e.domain, e.unique_id) for e in er.async_entries_for_config_entry(registry, entry_id)}
    assert before <= after, sorted(before - after)  # every old entity id and unique id survived
    assert not [e for e in after - before if "_2" in e[0]]  # and no duplicates were created beside them
    live = [e for e in before if hass.states.get(e[0]) is not None]
    assert len(live) >= len(before) // 2  # the old ids are the ones now carrying state
    await unload_all(hass)
    assert not net_guard.violations


async def test_reconfigure_aborts_when_the_server_reports_another_robot(hass, addon):
    old = local_entry(addon, account_type="dreame", username="u", password="p", country="us")
    old.add_to_hass(hass)
    addon.mac = "AA:BB:CC:00:00:99"
    result = await old.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST, CONF_PORT: addon.api_port}
    )
    assert result["type"] == "abort"
    assert hass.config_entries.async_get_entry(old.entry_id).data["account_type"] == "dreame"  # untouched


# ---- setup retry when HA starts before the add-on (EC-P7) ----------------------------------------------------------
async def test_addon_down_at_boot_retries_then_loads_without_reload(hass, addon, net_guard):
    entry = local_entry(addon)
    entry.add_to_hass(hass)
    port = addon.api_port
    addon.stop()
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    addon.start()
    assert addon.api_port == port
    from homeassistant.util import dt as dt_util
    from datetime import timedelta

    for _ in range(6):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=30))
        await hass.async_block_till_done(wait_background_tasks=True)
        if entry.state is ConfigEntryState.LOADED:
            break
    assert entry.state is ConfigEntryState.LOADED
    await unload_all(hass)
    assert not net_guard.violations


# ---- frontend / Dreame Vacuum Card: not set up for a local-only install ------------------------------------------------
async def test_frontend_is_not_set_up_when_every_entry_is_local(hass, addon):
    local_entry(addon).add_to_hass(hass)
    with patch("custom_components.dreame_vacuum.frontend.setup", new=AsyncMock()) as setup:
        assert await async_setup(hass, {})
    setup.assert_not_awaited()


async def test_frontend_is_still_set_up_for_a_cloud_entry(hass, addon):
    MockConfigEntry(domain=DOMAIN, data={"account_type": "dreame"}).add_to_hass(hass)
    with patch("custom_components.dreame_vacuum.frontend.setup", new=AsyncMock()) as setup:
        assert await async_setup(hass, {})
    setup.assert_awaited_once()


# ---- a local entry set up end to end: only the configured host, diagnostics work -----------------------------------------
async def test_local_entry_setup_touches_only_the_configured_host_and_diagnostics_work(hass, addon, net_guard):
    entry = local_entry(addon)  # no username, password or country at all
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("vacuum.test_robot") is not None
    diag = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(diag)
    assert "diagnostics_error" not in text, [k for k, v in diag.items() if "diagnostics_error" in json.dumps(v)]
    assert diag["entry"]["data"]["account_type"] == "mova_local"
    for secret in ("local_server_host", "local_server_port", HOST, "127.0.0.1", MAC):  # S2
        assert secret not in text, secret
    await unload_all(hass)
    assert net_guard.hosts <= {HOST} and not net_guard.violations
