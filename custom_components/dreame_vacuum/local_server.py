"""MOVA Local server mode: the one place that decides whether an entry talks to a local server (fork only)."""

from __future__ import annotations

from typing import Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

ACCOUNT_TYPE_MOVA_LOCAL: Final = "mova_local"
CONF_LOCAL_SERVER_HOST: Final = "local_server_host"
CONF_LOCAL_SERVER_PORT: Final = "local_server_port"
DEFAULT_PORT: Final = 13267


def is_mova_local(entry: ConfigEntry) -> bool:
    return entry.data.get("account_type") == ACCOUNT_TYPE_MOVA_LOCAL


def local_server_of(entry: ConfigEntry) -> tuple[str, int] | None:
    """(host, port) of the MOVA Local server for a local entry, else None."""
    if not is_mova_local(entry):
        return None
    return entry.data[CONF_LOCAL_SERVER_HOST], int(entry.data.get(CONF_LOCAL_SERVER_PORT, DEFAULT_PORT))


async def async_default_host(hass: HomeAssistant) -> str:
    """The Home Assistant host's first enabled IPv4 address; the add-on usually runs on the same machine."""
    from homeassistant.components import network

    for adapter in await network.async_get_adapters(hass):
        if adapter.get("enabled"):
            for ipv4 in adapter.get("ipv4") or []:
                if ipv4.get("address"):
                    return ipv4["address"]
    return ""


def addon_config_url(hass: HomeAssistant) -> str | None:
    """Ingress link to the MOVA Local add-on (found by its slug suffix), or None when there is no Supervisor."""
    try:
        from homeassistant.components.hassio import get_addons_info

        for slug in get_addons_info(hass) or {}:
            if slug.endswith("_mova_local"):
                return f"homeassistant://hassio/ingress/{slug}"
    except Exception:
        pass
    return None
