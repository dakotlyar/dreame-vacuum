"""Shared fixtures: the fake add-on with a throwaway test CA, and the network guard.

Run with the Home Assistant venv:  see tests/README.md
"""

from __future__ import annotations

import socket
import threading

import pytest

from tests.fake_addon.certs import make_ca_and_server
from tests.fake_addon.server import FakeAddon

MAC = "AA:BB:CC:00:00:01"
HOST = "127.0.0.1"


@pytest.fixture(autouse=True)
def _allow_loopback(socket_enabled):
    """The Home Assistant test plugin blocks sockets; the net_guard below is the real restriction."""
    from pytest_socket import socket_allow_hosts

    socket_allow_hosts(["127.0.0.1", "127.0.0.2"])


@pytest.fixture(scope="session")
def pki(tmp_path_factory):
    return make_ca_and_server(tmp_path_factory.mktemp("pki"))


@pytest.fixture
def test_ca(monkeypatch, pki):
    """The vendor root is read at call time (protocol.py _verify_chain): swap in the test CA."""
    from custom_components.dreame_vacuum.dreame import protocol

    monkeypatch.setattr(protocol, "DREAME_CLIENT_ROOT_CA", pki[0])
    return pki[0]


@pytest.fixture
def addon(pki, test_ca):
    server = FakeAddon(HOST, cert=pki[1])
    server.start()
    yield server
    server.stop()


class NetGuard:
    def __init__(self, allowed):
        self.allowed = set(allowed)
        self.hosts: set[str] = set()  # every host a lookup or connection was attempted for
        self.violations: list[str] = []

    def check(self, host, what):
        host = str(host).strip("[]")
        self.hosts.add(host)
        if host not in self.allowed:
            self.violations.append(f"{what} {host}")
            raise ConnectionRefusedError(f"net_guard: {what} {host} is not allowed")


@pytest.fixture
def net_guard(monkeypatch):
    guard = NetGuard({HOST})
    real_gai, real_cc, real_connect = socket.getaddrinfo, socket.create_connection, socket.socket.connect

    def gai(host, *a, **k):
        if host is not None:
            guard.check(host, "lookup of")
        return real_gai(host, *a, **k)

    def cc(address, *a, **k):
        guard.check(address[0], "connection to")
        return real_cc(address, *a, **k)

    def connect(sock, address):
        if isinstance(address, tuple):
            guard.check(address[0], "connect to")
        return real_connect(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", gai)
    monkeypatch.setattr(socket, "create_connection", cc)
    monkeypatch.setattr(socket.socket, "connect", connect)
    return guard


@pytest.fixture
def make_device(addon):
    """A DreameVacuumDevice in MOVA Local mode pointed at the fake add-on; disconnected at the end."""
    from custom_components.dreame_vacuum.dreame.device import DreameVacuumDevice

    devices = []

    def make(port=None):
        d = DreameVacuumDevice(
            "Test Robot", HOST, " ", MAC, None, None, None, True, "dreame", None, None,
            local_server=(HOST, port or addon.api_port),
        )
        devices.append(d)
        return d

    yield make
    for d in devices:
        try:
            d.disconnect()
        except Exception:
            pass
    assert not [t for t in threading.enumerate() if t.name.startswith("Thread-") and t.daemon is False]
