"""A fake MOVA Local add-on: the vendor-imitating HTTPS API plus a minimal MQTT 3.1.1 broker over TLS.

It replays the scrubbed fixtures in tests/fixtures/addon-0.3.20 and makes no outside connection. Both
listeners can be stopped and started again on the same ports in the middle of a test.

Modes (set on the object):
  silent      set of (siid, piid): a get_properties that asks for one of these hangs `relay_wait` seconds and
              then gets the add-on's "robot did not answer in time" (the real relay waits 15 s; tests use a
              fraction of a second)
  all_silent  the robot answers nothing at all
  robot_state None | "offline" | "error": the add-on's own failure replies for every relay call
  not_seen    every route answers 503 "robot not seen yet" (the add-on right after its restart)
  mac         the MAC the add-on reports (to test a mismatch)
"""

from __future__ import annotations

import json
import re
import socket
import ssl
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "addon-0.3.20"
FIXTURE_HOST = "192.0.2.10"


def load_fixtures() -> dict:
    exchanges = [json.loads(line) for line in (FIXTURES / "exchanges.jsonl").read_text().splitlines()]
    by_name = {}
    props = {}
    action = None
    for e in exchanges:
        if "response" not in e or not isinstance(e["response"], dict):
            continue
        by_name.setdefault(e["name"], e)
        if e["name"] != "send":
            continue
        req = e["request"]["data"]
        if req["method"] == "get_properties" and e["response"].get("code") == 0:
            for item in e["response"]["data"]["result"]:
                props[(item["siid"], item["piid"])] = item  # latest answer wins
        elif req["method"] == "action" and e["response"].get("code") == 0 and action is None:
            action = e["response"]["data"]["result"]
    pushes = [json.loads(line) for line in (FIXTURES / "mqtt.jsonl").read_text().splitlines()]
    return {"by_name": by_name, "props": props, "action": action, "pushes": pushes}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, status, body, headers=None, raw=False):
        data = body if raw else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream" if raw else "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        srv = self.server.addon
        srv.requests.append(("GET", self.path, None))
        if srv.not_seen:
            return self._send(503, srv.fail("robot not seen yet"), {"Retry-After": "30"})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        srv = self.server.addon
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        path = self.path.split("?")[0]
        if srv.not_seen:
            srv.requests.append(("POST", path, None))
            return self._send(503, srv.fail("robot not seen yet"), {"Retry-After": "30"})
        status, payload, raw = srv.route(path, body)
        self._send(status, payload, raw=raw)


class FakeAddon:
    def __init__(self, host="127.0.0.1", api_port=0, mqtt_port=0, cert=None):
        self.host = host
        self.fx = load_fixtures()
        self.cert = cert  # (certfile, keyfile)
        self.silent: set = set()
        self.all_silent = False
        self.robot_state = None
        self.not_seen = False
        self.relay_wait = 0.2
        self.mac = None  # override of the reported MAC
        self.model = None  # override of the reported model (an unsupported robot)
        self.photo = b""  # bytes served for getDeiviceFile
        self.requests: list = []  # (method, path, relay method/params)
        self.relayed: list = []  # (method, [(siid, piid)...]) in order
        self.silent_hits = 0  # relay calls that were left hanging
        self.mqtt_connects = 0
        self.mqtt_subscribes: list = []
        self._api_port, self._mqtt_port = api_port, mqtt_port
        self._http = None
        self._mqtt_sock = None
        self._conns: list = []
        self._threads: list = []

    # ---- lifecycle ------------------------------------------------------------------------------------
    @property
    def api_port(self):
        return self._api_port

    @property
    def mqtt_port(self):
        return self._mqtt_port

    def _ctx(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*self.cert)
        return ctx

    def start(self):
        ctx = self._ctx()

        class Server(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = False
            block_on_close = True

            def get_request(inner):
                sock, addr = inner.socket.accept()
                try:
                    sock = ctx.wrap_socket(sock, server_side=True)
                except (ssl.SSLError, OSError):
                    sock.close()
                    raise OSError("handshake failed")
                self._conns.append(sock)
                return sock, addr

            def handle_error(inner, request, client_address):
                pass

        self._http = Server((self.host, self._api_port), _Handler)
        self._http.addon = self
        self._api_port = self._http.server_address[1]
        self._spawn(self._http.serve_forever, poll_interval=0.05)

        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((self.host, self._mqtt_port))
        s.listen(5)
        self._mqtt_port = s.getsockname()[1]
        self._mqtt_sock = s
        self._spawn(self._mqtt_accept, s, ctx)

    def _spawn(self, fn, *args, **kwargs):
        t = threading.Thread(target=fn, args=args, kwargs=kwargs, daemon=True, name="fake-addon")
        self._threads.append(t)
        t.start()

    def stop(self):
        http, self._http = self._http, None
        if http:
            http.shutdown()  # stop accepting
        if self._mqtt_sock:
            try:
                self._mqtt_sock.shutdown(socket.SHUT_RDWR)  # wakes accept()
            except OSError:
                pass
            self._mqtt_sock.close()
            self._mqtt_sock = None
        for c in self._conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                c.close()
            except OSError:
                pass
        self._conns.clear()
        if http:
            http.server_close()  # joins the handler threads, their connections are closed now
        for t in self._threads:
            t.join(3)
        self._threads.clear()

    # ---- HTTP API -------------------------------------------------------------------------------------
    @staticmethod
    def fail(msg):
        return {"code": -1, "success": False, "msg": msg}

    def _fixture_response(self, name):
        text = json.dumps(self.fx["by_name"][name]["response"])
        text = text.replace(f"{FIXTURE_HOST}:19973", f"{self.host}:{self._mqtt_port}")
        text = text.replace(f"{FIXTURE_HOST}:13267", f"{self.host}:{self._api_port}")
        if self.mac:
            text = text.replace("AA:BB:CC:00:00:01", self.mac)
        if self.model:
            text = text.replace("dreame.vacuum.r9493h", self.model)
        return json.loads(text)

    def route(self, path, body):
        if path == "/file-bridge/user/getDeiviceFile":
            self.requests.append(("POST", path, None))
            return 200, self.photo, True
        names = {
            "/dreame-auth/oauth/token": "login",
            "/dreame-user-iot/iotuserbind/device/listV2": "listV2",
            "/dreame-user-iot/iotuserbind/device/info": "info",
            "/dreame-user-iot/iotstatus/devOTCInfo": "devOTCInfo",
            "/dreame-user-iot/iotstatus/history": "history",
            "/dreame-user-iot/iotuserdata/getDeviceData": "kv_get",
            "/dreame-user-iot/iotfile/getDownloadUrl": "interim_url",
        }
        if path in names:
            self.requests.append(("POST", path, None))
            name = names[path]
            if name == "history" and "history" not in self.fx["by_name"]:
                return 200, {"code": 0, "success": True, "data": {"list": []}}, False
            return 200, self._fixture_response(name), False
        if re.fullmatch(r"/dreame-iot-com-[^/]*/device/sendCommand", path):
            return self._relay(path, body)
        self.requests.append(("POST", path, None))
        return 200, {"code": 0, "success": True, "data": {}}, False

    def _relay(self, path, body):
        outer = json.loads(body)
        data = outer["data"] if isinstance(outer.get("data"), dict) else json.loads(outer["data"])["data"]
        method, params = data["method"], data["params"]
        keys = [(p["siid"], p["piid"]) for p in params] if method == "get_properties" else []
        self.requests.append(("POST", path, method))
        self.relayed.append((method, keys))
        if self.robot_state == "offline":
            return 200, self.fail("robot offline"), False
        if self.robot_state == "error":
            return 200, self.fail("robot returned an error"), False
        if method == "get_properties":
            if self.all_silent or any(k in self.silent for k in keys):
                self.silent_hits += 1
                time.sleep(self.relay_wait)
                return 200, self.fail("robot did not answer in time"), False
            result = []
            for p in params:
                item = self.fx["props"].get((p["siid"], p["piid"]))
                result.append({**item, "did": p["did"]} if item else {**p, "code": -1})
            return 200, {"code": 0, "success": True, "data": {"id": data["id"], "result": result}}, False
        if method == "action":
            return 200, {"code": 0, "success": True, "data": {"id": data["id"], "result": self.fx["action"]}}, False
        return 200, self.fail("robot returned an error"), False

    # ---- MQTT broker ----------------------------------------------------------------------------------
    def _mqtt_accept(self, listener, ctx):
        while True:
            try:
                sock, _ = listener.accept()
            except OSError:
                return
            self._spawn(self._mqtt_conn, sock, ctx)

    @staticmethod
    def _read(sock, n):
        buf = b""
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise OSError("closed")
            buf += chunk
        return buf

    def _packet(self, sock):
        first = self._read(sock, 1)[0]
        mult, length = 1, 0
        while True:
            b = self._read(sock, 1)[0]
            length += (b & 127) * mult
            mult *= 128
            if not b & 128:
                break
        return first, self._read(sock, length) if length else b""

    def _mqtt_conn(self, sock, ctx):
        try:
            sock = ctx.wrap_socket(sock, server_side=True)
            self._conns.append(sock)
            while True:
                first, payload = self._packet(sock)
                kind = first >> 4
                if kind == 1:  # CONNECT
                    self.mqtt_connects += 1
                    sock.sendall(b"\x20\x02\x00\x00")
                elif kind == 8:  # SUBSCRIBE
                    pid = struct.unpack("!H", payload[:2])[0]
                    i, granted, topics = 2, b"", []
                    while i < len(payload):
                        n = struct.unpack("!H", payload[i : i + 2])[0]
                        topics.append(payload[i + 2 : i + 2 + n].decode())
                        granted += bytes([min(payload[i + 2 + n], 1)])
                        i += 3 + n
                    self.mqtt_subscribes.extend(topics)
                    sock.sendall(b"\x90" + bytes([2 + len(granted)]) + struct.pack("!H", pid) + granted)
                    for push in self.fx["pushes"][:5]:
                        t = push["topic"].encode()
                        body = struct.pack("!H", len(t)) + t + json.dumps(push["payload"]).encode()
                        sock.sendall(b"\x30" + self._varlen(len(body)) + body)
                elif kind == 12:  # PINGREQ
                    sock.sendall(b"\xd0\x00")
                elif kind == 14:
                    return
        except (OSError, ssl.SSLError):
            pass

    @staticmethod
    def _varlen(n):
        out = b""
        while True:
            b, n = n % 128, n // 128
            out += bytes([b | (128 if n else 0)])
            if not n:
                return out
