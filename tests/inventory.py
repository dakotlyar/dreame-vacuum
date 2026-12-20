"""The static outbound inventory: every place in the integration that can reach a network host.

Line numbers are left out on purpose so the pin survives a rebase; a changed or new entry is what the rebase
gate (design §5) has to explain. Regenerate with:  UPDATE_PIN=1 pytest tests/test_inventory.py
"""

from __future__ import annotations

import base64
import json
import re
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "dreame_vacuum"
PIN = Path(__file__).resolve().parent / "outbound_inventory.pin"

# (kind, regex): call sites and imports that can open a connection
KINDS = [
    ("url", re.compile(r"https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%{}-]*[A-Za-z0-9/{}]")),
    ("requests", re.compile(r"\brequests\.(?:get|post|put|session|Session|request)\b")),
    ("aiohttp", re.compile(r"\baiohttp\b|\bClientSession\b|\bahttp\b|^import aiohttp as \w+")),
    ("urllib", re.compile(r"\burlopen\b|\burllib\.request\b")),
    ("socket", re.compile(r"\bsocket\.(?:create_connection|connect|getaddrinfo|gethostbyname)\b|\.connect\(\s*(?:host|\(self)")),
    ("mqtt", re.compile(r"\._client\.connect\(|\bclient\.connect\(")),
    ("websocket", re.compile(r"\bwebsockets?\.(?:connect|create_connection)\b")),
]


def decoded_hosts() -> list[str]:
    from custom_components.dreame_vacuum.dreame import protocol

    table = json.loads(zlib.decompress(base64.b64decode(protocol.DREAME_STRINGS), zlib.MAX_WBITS | 32))
    pat = re.compile(r"https?://|\.(?:com|tech|cn|net|io|cloud|org)\b")
    return [f"DREAME_STRINGS[{i}] | {s}" for i, s in enumerate(table) if isinstance(s, str) and pat.search(s)]


def inventory() -> list[str]:
    lines: list[str] = []
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        counts: dict[tuple[str, str], int] = {}
        for text in path.read_text(encoding="utf-8").splitlines():
            for kind, rx in KINDS:
                for m in rx.finditer(text):
                    token = m.group(0) if kind == "url" else kind
                    counts[(kind, token)] = counts.get((kind, token), 0) + 1
        for (kind, token), n in sorted(counts.items()):
            lines.append(f"{rel} | {kind} | {token} | x{n}")
    lines += decoded_hosts()
    manifest = json.loads((ROOT / "manifest.json").read_text())
    lines.append("manifest requirements | " + ", ".join(sorted(manifest.get("requirements", []))))
    lines.append("manifest dependencies | " + ", ".join(sorted(manifest.get("dependencies", []))))
    return lines
