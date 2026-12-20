"""Record what the integration's own library sends to, and gets from, a MOVA Local add-on.

Read-only by construction. Every HTTP request passes `_guard` before it is sent:
  * only an allow-list of read endpoints (login, device list/info/OTC, props, history, kv get, file url, GET file);
  * the relay endpoint only for `get_properties` and the 6/1 map request (action siid 6 aiid 1);
  * `set_properties`, every other action, setDeviceData and getDeiviceFile are refused (the last one can make
    the robot upload a photo).
No socket may connect anywhere but the add-on host.

Everything that reaches disk is scrubbed first (`Scrubber`). Map frames, map files and anything big go to
`--local-dir` (git-ignored), unscrubbed.

    python record_addon.py check-ip  --host 192.0.2.10 --mac AA:BB:..   # does the API answer by IP?
    python record_addon.py record    --host us.iot.dreame.tech --mac AA:BB:.. --out ../fixtures/addon-0.3.20

Needs the integration's own dependencies (paho-mqtt, cryptography, pyOpenSSL, certifi, numpy, pillow, ...)
and the integration's `dreame` package importable as `dv.dreame` (see `--pkg`, a dir that holds `dv/dreame`).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import socket
import sys
import time
from pathlib import Path

ALLOWED_STATES = {2, 6, 8, 13}  # idle, charging, drying, charging completed: docked, not cleaning
FAKE = {
    "did": "-1000000001",
    "uid": "FAKEUID0001",
    "mac": "AA:BB:CC:00:00:01",
    "sn": "FAKESN000000001",
    "name": "Test Robot",
    "lan": "192.0.2.10",
    "robot_ip": "192.0.2.50",
    "ssid": "FakeWiFi",
    "token": "faketoken0000000000000000000001",
}
# keys whose value is replaced whatever it holds
REDACT_KEYS = {
    "access_token": "token", "refresh_token": "token", "token": "token", "key": "token", "secret": "token",
    "password": "token", "authorization": "token", "sign": "token", "signature": "token",
    "did": "did", "uid": "uid", "masterUid": "uid", "masterUid2UUID": "uid", "uuid": "uid",
    "mac": "mac", "bssid": "mac", "sn": "sn", "masterName": "name", "customName": "name",
    "nickName": "name", "email": "name", "ssid": "ssid", "ip": "robot_ip", "localip": "robot_ip",
    "localIp": "robot_ip", "gw": "robot_ip", "ManualCode": "token", "QRCode": "token",
}
IPV4 = re.compile(r"\b(?:192\.168|172\.(?:1[6-9]|2\d|3[01])|10\.\d{1,3})\.\d{1,3}\.\d{1,3}\b")
SERIAL = re.compile(r"\b[A-Z]\d{4}[A-Z]\d{2}[A-Z0-9]{8,}\b")  # robot serial numbers, e.g. R9493K61...
MACRE = re.compile(r"\b[0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5}\b")


class Scrubber:
    def __init__(self):
        self.terms: dict[str, str] = {}  # exact strings learned from live data -> fake

    def learn(self, real, fake_key, fake=None):
        if real is None:
            return
        real = str(real)
        if len(real) < 3 or real in ("-1", " "):
            return
        fake = fake or FAKE[fake_key]
        self.terms[real] = fake
        if fake_key == "mac":
            for v in (real.lower(), real.upper(), real.replace(":", "-"), real.replace(":", "").lower(),
                      real.replace(":", "").upper()):
                self.terms[v] = fake

    def text(self, s: str) -> str:
        for real in sorted(self.terms, key=len, reverse=True):
            s = s.replace(real, self.terms[real])
        s = IPV4.sub(FAKE["lan"], s)
        s = MACRE.sub(FAKE["mac"], s)
        s = SERIAL.sub(FAKE["sn"], s)
        return s

    def obj(self, o, key=None):
        if isinstance(o, dict):
            if "bssid" in o and isinstance(o.get("siid"), str):  # Wi-Fi block of devOTCInfo: "siid" is the SSID
                o = {**o, "siid": FAKE["ssid"]}
            return {self.text(str(k)): self.obj(v, k) for k, v in o.items()}
        if isinstance(o, list):
            return [self.obj(v) for v in o]
        if key in REDACT_KEYS and o not in (None, "", " "):
            if isinstance(o, int) and not isinstance(o, bool):
                try:
                    return int(FAKE[REDACT_KEYS[key]])
                except ValueError:
                    return 1
            return FAKE[REDACT_KEYS[key]]
        if isinstance(o, str):
            t = self.text(o)
            # nested JSON strings (properties carry them): scrub inside as well
            if t[:1] in "{[":
                try:
                    return json.dumps(self.obj(json.loads(t)), separators=(",", ":"))
                except ValueError:
                    pass
            return t
        return o


class Guard(Exception):
    pass


def main_import(pkg: str):
    sys.path.insert(0, pkg)
    from dv.dreame import protocol as P  # noqa: E402
    return P


class Recorder:
    def __init__(self, P, host, api_base, out: Path, local: Path, scrub: Scrubber, request_cap=250):
        self.P, self.host, self.api_base = P, host, api_base
        self.out, self.local, self.scrub = out, local, scrub
        self.exchanges: list[dict] = []
        self.mqtt: list[dict] = []
        self.robot_requests = 0
        self.cap = request_cap
        self.t0 = time.time()
        self.phase = "setup"
        self.allowed_ip = None

    # ---- guards -------------------------------------------------------------------------------------------
    def install(self):
        P = self.P
        cls = P.DreameVacuumDreameHomeCloudProtocol
        rec = self
        orig_http = cls._http
        orig_msg = cls._on_client_message
        if self.api_base:
            cls.get_api_url = lambda self_: rec.api_base

        def http(self_, method, url, headers, body, timeout):
            rec._guard(self_, method, url, body)
            t = time.time()
            try:
                status, content = orig_http(self_, method, url, headers, body, timeout)
            except Exception as ex:
                rec.exchanges.append({"phase": rec.phase, "t": round(t - rec.t0, 2),
                                      "dt": round(time.time() - t, 2), "name": rec.classify(self_, method, url),
                                      "method": method, "error": type(ex).__name__, "timeout_s": timeout,
                                      "request": rec._req_for_error(body)})
                raise
            rec._record(self_, method, url, body, status, content, t)
            return status, content

        def msg(client, self_, message):
            rec._record_mqtt(message)
            return orig_msg(client, self_, message)

        cls._http = http
        cls._on_client_message = staticmethod(msg)

        real_connect = socket.socket.connect

        def connect(sock, address):
            h = address[0] if isinstance(address, tuple) else None
            if h not in (None, "127.0.0.1", "::1") and rec.allowed_ip and h != rec.allowed_ip:
                raise Guard(f"connection to {h} refused: only the add-on at {rec.allowed_ip} is allowed")
            return real_connect(sock, address)

        socket.socket.connect = connect

    def _paths(self, proto):
        s = proto._strings
        host = f"-{proto._host.split('.')[0]}" if proto._host else ""
        return {
            "login": f"/{s[12]}".replace("//", "/"),
            "listV2": f"{s[18]}/{s[19]}/{s[22]}/{s[23]}",
            "info": f"{s[18]}/{s[19]}/{s[22]}/{s[24]}",
            "devOTCInfo": f"{s[18]}/{s[20]}/{s[25]}",
            "props": f"{s[18]}/{s[20]}/{s[36]}",
            "history": f"{s[18]}/{s[20]}/{s[38]}",
            "kv_get": f"{s[18]}/{s[21]}/{s[39]}",
            "file_url": f"{s[18]}/{s[34]}/{s[49]}",
            "interim_url": f"{s[18]}/{s[34]}/{s[48]}",
            "send": f"{s[32]}{host}/{s[22]}/{s[33]}",
            "_kv_set": f"{s[18]}/{s[21]}/{s[40]}",
            "_device_file": s[54],
        }

    def classify(self, proto, method, url) -> str:
        path = url.split("://", 1)[-1].split("/", 1)[-1].split("?")[0]
        path = "/" + path.lstrip("/")
        if method == "GET":
            return "file"
        for name, p in self._paths(proto).items():
            if path.rstrip("/").endswith(p.strip("/").rstrip("/")):
                return name
        return "unknown:" + path

    def _guard(self, proto, method, url, body):
        name = self.classify(proto, method, url)
        if name.startswith("_") or name.startswith("unknown"):
            raise Guard(f"refused {method} {name}")
        if method == "GET":
            host = url.split("://", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0]
            if host != self.allowed_ip and host != self.host:
                raise Guard(f"refused GET to {host}")
            return
        if name == "send":
            data = self._send_data(body)
            m = data.get("method")
            params = data.get("params")
            if m == "get_properties":
                pass
            elif m == "action" and isinstance(params, dict) and (params.get("siid"), params.get("aiid")) == (6, 1):
                pass
            else:
                raise Guard(f"refused relay method {m} {json.dumps(params)[:80]}")
            self.robot_requests += 1
            if self.robot_requests > self.cap:
                raise Guard("robot request cap reached")

    @staticmethod
    def _send_data(body):
        outer = json.loads(body)
        if isinstance(outer.get("data"), str):  # the dreame cloud wraps the signed params in {"data": "<json>"}
            outer = json.loads(outer["data"])
        return outer.get("data") or {}

    # ---- recording ----------------------------------------------------------------------------------------
    def _record(self, proto, method, url, body, status, content, t):
        name = self.classify(proto, method, url)
        path = "/" + url.split("://", 1)[-1].split("/", 1)[-1].split("?")[0].lstrip("/")
        rec = {"phase": self.phase, "t": round(t - self.t0, 2), "dt": round(time.time() - t, 2), "name": name,
               "method": method, "path": self.scrub.text(path), "status": status}
        if method == "GET":
            self._save_local(f"file-{len(self.exchanges):03d}", content)
            rec["size"] = len(content)
            rec["sha256"] = hashlib.sha256(content).hexdigest()
            rec["local_file"] = f"file-{len(self.exchanges):03d}.bin"
        else:
            if name != "login" and body:
                try:
                    req = json.loads(body)
                    if isinstance(req.get("data"), str):
                        req = json.loads(req["data"])
                    req.pop("sign", None)  # per-request signature fields hold no fixture value
                    for k in [k for k in req if len(k) <= 12 and re.fullmatch(r"[a-z0-9_]*", k) and k.startswith("_")]:
                        req.pop(k)
                    rec["request"] = self.scrub.obj(req)
                except ValueError:
                    rec["request"] = "<unparsed>"
            else:
                rec["request"] = "<login form omitted>"
            try:
                resp = json.loads(content)
                text = json.dumps(resp)
                if len(text) > 200_000 or self._looks_like_map(resp):
                    self._save_local(f"resp-{len(self.exchanges):03d}", content)
                    rec["response"] = "<local-only>"
                    rec["local_file"] = f"resp-{len(self.exchanges):03d}.bin"
                else:
                    rec["response"] = self.scrub.obj(resp)
            except ValueError:
                rec["response_b64"] = base64.b64encode(content).decode()
        self.exchanges.append(rec)

    def _req_for_error(self, body):
        try:
            req = json.loads(body)
            if isinstance(req.get("data"), str):
                req = json.loads(req["data"])
            req.pop("sign", None)
            return self.scrub.obj(req)
        except Exception:
            return "<unparsed>"

    @staticmethod
    def _looks_like_map(resp) -> bool:
        return False

    def _record_mqtt(self, message):
        raw = message.payload
        rec = {"phase": self.phase, "t": round(time.time() - self.t0, 2),
               "topic": self.scrub.text(message.topic), "qos": message.qos}
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            payload = None
        text = raw.decode("utf-8", "replace")
        if payload is None or len(text) > 3000:
            n = f"mqtt-{len(self.mqtt):03d}"
            self._save_local(n, raw)
            rec["payload"] = "<local-only>"
            rec["size"] = len(raw)
            rec["local_file"] = n + ".bin"
        else:
            rec["payload"] = self.scrub.obj(payload)
        self.mqtt.append(rec)

    def _save_local(self, name, data: bytes):
        self.local.mkdir(parents=True, exist_ok=True)
        (self.local / (name + ".bin")).write_bytes(data)


def addon_ip(host):
    return socket.getaddrinfo(host, None, socket.AF_INET)[0][4][0]


def new_protocol(P, rec, mac):
    return P.DreameVacuumDreameHomeCloudProtocol("local", "local", "dreame", "us", None, None)


def learn_from_info(scrub, proto, devices, info, mac):
    scrub.learn(mac, "mac")
    scrub.learn(proto._did, "did")
    scrub.learn(proto._uid, "uid")
    for dev in (devices or {}).get("page", {}).get("records", []):
        for k, kind in (("did", "did"), ("masterUid", "uid"), ("uid", "uid"), ("sn", "sn"),
                        ("customName", "name"), ("masterName", "name"), ("mac", "mac")):
            if dev.get(k):
                scrub.learn(dev[k], kind)
        di = dev.get("deviceInfo") or {}
        if di.get("displayName"):
            scrub.learn(di["displayName"], "name")
        if dev.get("bindDomain"):  # host:port of the add-on broker
            scrub.learn(dev["bindDomain"].split(":")[0], "lan")
    for k in ("sn", "customName", "masterName", "ip", "ssid"):
        if isinstance(info, dict) and info.get(k):
            scrub.learn(info[k], {"ip": "robot_ip"}.get(k, k if k in FAKE else "name"))


# ---------------------------------------------------------------------------------------------------------
def cmd_check_ip(a):
    P = main_import(a.pkg)
    scrub = Scrubber()
    ip = addon_ip(a.host) if not a.host.replace(".", "").isdigit() else a.host
    rec = Recorder(P, a.host, f"https://{a.host}:{a.port}", Path(a.out), Path(a.local_dir), scrub)
    rec.allowed_ip = ip
    rec.install()
    result = {"addressed_as": "ip" if a.host.replace(".", "").isdigit() else "name", "port": a.port}
    proto = new_protocol(P, rec, a.mac)
    ok = proto.login()
    result["login"] = bool(ok)
    mac_info = proto.get_info(a.mac) if ok else (None, None)
    result["get_info_found_robot"] = mac_info != (None, None)
    result["broker_host_in_device_record_is_private"] = bool(proto._host and P._is_local_host(proto._host.split(":")[0]))
    result["tls_verified_via"] = "vendor private CA chain (DreameTLSSocket private_ca path; no hostname check)"
    result["exchanges"] = [{k: e[k] for k in ("name", "status", "dt")} for e in rec.exchanges]
    print(json.dumps(result, indent=2))
    proto.disconnect()


def cmd_record(a):
    P = main_import(a.pkg)
    from dv.dreame.device import DreameVacuumDevice  # noqa: E402
    from dv.dreame import device as D  # noqa: E402
    out, local = Path(a.out), Path(a.local_dir)
    out.mkdir(parents=True, exist_ok=True)
    scrub = Scrubber()
    ip = addon_ip(a.host) if not a.host.replace(".", "").isdigit() else a.host
    api_base = f"https://{a.host}:{a.port}" if a.by_ip else None
    rec = Recorder(P, a.host, api_base, out, local, scrub)
    rec.allowed_ip = ip
    scrub.learn(ip, "lan")
    scrub.learn(a.host, "lan")
    rec.install()

    # ---- phase 0: docked? uses one probe protocol, one small read ------------------------------------------
    rec.phase = "precheck"
    pro = new_protocol(P, rec, a.mac)
    assert pro.login(), "login failed"
    devices = pro.get_devices()
    pro.get_info(a.mac)
    info = pro.get_device_info()
    learn_from_info(scrub, pro, devices, info, a.mac)
    rec.exchanges.clear()  # the real ones come from the device run below
    state = pro.send("get_properties", [{"did": "x", "siid": 2, "piid": 1}, {"did": "x", "siid": 4, "piid": 1}],
                     retry_count=0, timeout=17)
    st = {(x.get("siid"), x.get("piid")): x.get("value") for x in (state or [])}
    print("state/status:", st)
    if st.get((2, 1)) not in ALLOWED_STATES:
        pro.disconnect()
        sys.exit(f"SKIPPED: robot state {st.get((2, 1))} is not docked/idle (allowed {sorted(ALLOWED_STATES)})")
    pro.disconnect()
    rec.exchanges.clear()
    rec.mqtt.clear()

    # ---- phase 1: the integration's own first refresh, then polls -----------------------------------------
    rec.phase = "first_refresh"
    rec.t0 = time.time()
    dev = DreameVacuumDevice("Test Robot", a.host, " ", a.mac, "local", "local", "us", True, "dreame", None, None)
    t = time.time()
    dev.update()
    print(f"first refresh {time.time() - t:.1f}s state={dev.status.state} props={len(dev.data)} "
          f"robot requests so far={rec.robot_requests}")
    learn_from_info(scrub, dev._protocol.cloud, None, dev.info if isinstance(dev.info, dict) else None, a.mac)
    for n in range(a.polls):
        rec.phase = f"poll_{n + 1}"
        time.sleep(a.interval)
        t = time.time()
        dev.update()
        print(f"poll {n + 1}: {time.time() - t:.1f}s, requests={rec.robot_requests}")
        st = dev.status.state
        if int(getattr(st, "value", st) or 0) not in ALLOWED_STATES:
            print("robot left the docked states, stopping", st)
            break
    time.sleep(3)  # let MQTT pushes arrive

    # ---- phase 2: the 4.66 failure, once ---------------------------------------------------------------------
    silent = {}
    if a.silent_once:
        rec.phase = "silent_4_66"
        before = len(rec.exchanges)
        cl = dev._protocol.cloud
        t = time.time()
        r = cl.send("get_properties", [{"did": "x", "siid": 4, "piid": 66}], retry_count=0, timeout=17)
        print("4.66 ->", r, round(time.time() - t, 1), "s")
        silent = {"4.66": {"answered": r is not None, "after_s": round(time.time() - t, 1)}}
        # `send` hides the failure body; the exchange is in rec.exchanges (status 200, code -1)
    dev.disconnect()

    # ---- write ------------------------------------------------------------------------------------------------
    write_fixtures(rec, out, silent)
    print("written to", out, "| local-only files in", local)


def write_fixtures(rec: Recorder, out: Path, silent):
    first = {}
    for e in rec.exchanges:
        first.setdefault(e["name"], e)
    for name in ("login", "listV2", "info", "devOTCInfo", "props", "history", "kv_get", "file_url", "interim_url"):
        if name in first:
            (out / f"{name}.json").write_text(json.dumps(first[name], indent=1, sort_keys=False) + "\n")
    with (out / "exchanges.jsonl").open("w") as f:
        for e in rec.exchanges:
            f.write(json.dumps(e, separators=(",", ":")) + "\n")
    with (out / "mqtt.jsonl").open("w") as f:
        for m in rec.mqtt:
            f.write(json.dumps(m, separators=(",", ":")) + "\n")
    (out / "silent.json").write_text(json.dumps(silent, indent=1) + "\n")


def cmd_synth(a):
    """Failure replies the add-on can give but a healthy run never shows. Taken from the add-on's cloud_api.py
    (fail() = {"code": -1, "success": false, "msg": ...}; 503 carries Retry-After: 30). Not recorded live."""
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)

    def fail(msg):
        return {"code": -1, "success": False, "msg": msg}

    synth = {
        "robot_not_seen_yet": {"status": 503, "headers": {"Retry-After": "30"}, "body": fail("robot not seen yet"),
                               "applies_to": "every route, login included, until the add-on has seen the robot"},
        "robot_offline": {"status": 200, "body": fail("robot offline"), "applies_to": "sendCommand relay"},
        "robot_did_not_answer": {"status": 200, "body": fail("robot did not answer in time"), "after_s": 15,
                                 "applies_to": "sendCommand relay; recorded live once, see exchanges.jsonl phase silent_4_66"},
        "robot_error": {"status": 200, "body": fail("robot returned an error"), "applies_to": "sendCommand relay"},
        "connection_refused": {"error": "ConnectionRefusedError", "applies_to": "add-on stopped"},
    }
    (out / "synthetic_failures.json").write_text(json.dumps(synth, indent=1) + "\n")
    try:
        from PIL import Image
    except ImportError:
        return
    img = Image.new("RGB", (64, 48))
    img.putdata([(x * 4 % 256, y * 5 % 256, 128) for y in range(48) for x in range(64)])
    img.save(out / "photo_synthetic.jpg", "JPEG", quality=60)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["check-ip", "record", "synth"])
    ap.add_argument("--host", default="", help="add-on host name or IP (the API host)")
    ap.add_argument("--port", type=int, default=13267)
    ap.add_argument("--mac", default="")
    ap.add_argument("--pkg", default="", help="dir containing dv/dreame (a shim or symlink)")
    ap.add_argument("--out", default="fixtures/addon-0.3.20")
    ap.add_argument("--local-dir", default="local")
    ap.add_argument("--by-ip", action="store_true", help="address the API by --host instead of the library's name")
    ap.add_argument("--polls", type=int, default=6)
    ap.add_argument("--interval", type=float, default=30)
    ap.add_argument("--silent-once", action="store_true", help="send the 4.66 get_properties once (hangs ~15 s)")
    a = ap.parse_args()
    {"check-ip": cmd_check_ip, "record": cmd_record, "synth": cmd_synth}[a.cmd](a)


if __name__ == "__main__":
    main()
