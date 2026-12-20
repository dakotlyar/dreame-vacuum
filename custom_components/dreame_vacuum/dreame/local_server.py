"""MOVA Local server connection (fork only).

The MOVA Local add-on answers the Dreame cloud API on its own host and port and runs the MQTT broker that
the device record names. This protocol is the normal Dreame cloud protocol pointed at that one host:
the vendor certificate chain is trusted for it only and every other host is refused, so nothing in local
mode can reach a cloud or any other server.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from .protocol import DreameVacuumDreameHomeCloudProtocol, LOCAL_RELAY_TIMEOUT_MSG

_LOGGER = logging.getLogger(__name__)

# The add-on never checks credentials; the login call only needs something to send. Never stored or shown.
_PLACEHOLDER_USER = "local"
_PLACEHOLDER_PASSWORD = "local"

REPROBE_SECONDS = 30 * 60


class DreameVacuumLocalServerProtocol(DreameVacuumDreameHomeCloudProtocol):
    local_server = True

    def __init__(self, host: str, port: int, device_id: str = None) -> None:
        super().__init__(_PLACEHOLDER_USER, _PLACEHOLDER_PASSWORD, "dreame", "eu", None, device_id)
        self.server_host = host.strip("[]").lower()
        self.server_port = int(port)
        self.last_status = None  # HTTP status of the last request, for the config flow (503 = robot not seen yet)

    def get_api_url(self) -> str:
        host = f"[{self.server_host}]" if ":" in self.server_host else self.server_host
        return f"https://{host}:{self.server_port}"

    def _check_host(self, host: str) -> None:
        if (host or "").strip("[]").lower() != self.server_host:
            raise ConnectionRefusedError("not the MOVA Local server")

    def _trust_private_ca(self, host: str) -> bool:
        return (host or "").strip("[]").lower() == self.server_host

    def _broker_address(self, bind_domain_host: str):
        # The broker runs on the same server; only its port comes from the device record
        return self.server_host, None

    def _http(self, method, url, headers, body, timeout):
        self.last_status = None
        status, content = super()._http(method, url, headers, body, timeout)
        self.last_status = status
        return status, content


def property_key(item: dict[str, Any]) -> tuple[int, int]:
    return item["siid"], item["piid"]


class SilentProperties:
    """Finds and remembers properties the robot never answers, so one of them cannot fail every update.

    Owned by the device. A batch that fails with the add-on's "robot did not answer in time" is split in
    halves to find the property; if nothing answered in the same update, it is the robot that is silent and
    the update fails as before. Silent properties are left out of batches, asked again alone every 30 minutes
    and forgiven when answered or pushed.
    """

    def __init__(self, protocol, initial_items=(), clock=time.monotonic, reprobe_seconds=REPROBE_SECONDS) -> None:
        self._protocol = protocol
        self._clock = clock
        self._reprobe = reprobe_seconds
        self._silent: dict[tuple[int, int], tuple[float, dict]] = {
            property_key(item): (clock(), item) for item in initial_items
        }
        self.answered = False

    @property
    def keys(self) -> set:
        return set(self._silent)

    def begin(self) -> None:
        """Start of one update: nothing has answered yet."""
        self.answered = False

    def clear(self, key: tuple[int, int]) -> None:
        self._silent.pop(key, None)

    def filter(self, *lists):
        """The lists without the silent properties."""
        return tuple([item for item in items if property_key(item) not in self._silent] for items in lists)

    def due(self) -> list[dict]:
        now = self._clock()
        return [item for t, item in self._silent.values() if now - t >= self._reprobe]

    def read(self, batch: list[dict], timeout=None):
        """get_properties for the batch; None when the device itself is not answering."""
        result = self._get(batch, timeout)
        if result is None and self._protocol.last_failure == LOCAL_RELAY_TIMEOUT_MSG:
            result = self._bisect(batch)
        if result is None:
            # optional reads leave this alone; the device is really not answering, so poll as disconnected
            self._protocol._connected = False
        return result

    def _get(self, batch, timeout=None):
        result = self._protocol.get_properties(batch, timeout=timeout, optional=True)
        if result is not None:
            self.answered = True
            for item in batch:
                self.clear(property_key(item))
        return result

    def _mark(self, item: dict) -> None:
        key = property_key(item)
        if key not in self._silent:
            _LOGGER.debug("%s.%s does not answer; skipping it, rechecked every %d min", *key, self._reprobe // 60)
        self._silent[key] = (self._clock(), item)

    def _bisect(self, batch: list[dict]):
        if len(batch) == 1:
            if not self.answered:
                return None  # nothing answered: the robot is silent, not this property
            self._mark(batch[0])
            return []
        mid = len(batch) // 2
        results, failed = [], []
        for half in (batch[:mid], batch[mid:]):
            result = self._get(half)
            if result is not None:
                results.extend(result)
            elif self._protocol.last_failure != LOCAL_RELAY_TIMEOUT_MSG:
                return None  # transport trouble, 503, robot offline: not a property problem
            else:
                failed.append(half)
        if failed and not self.answered:
            return None  # nothing answered at all: the robot is silent, stop asking
        for half in failed:  # after the other half: it may have proven the robot is alive
            result = self._bisect(half)
            if result is None:
                return None
            results.extend(result)
        return results
