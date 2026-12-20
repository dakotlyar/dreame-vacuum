# Recorded MOVA Local add-on 0.3.20 traffic (scrubbed)

Recorded by `tests/recorder/record_addon.py` with the integration's own `dreame/` library against a live
add-on, robot docked and drying its mop, read-only (get_properties, device list/info/OTC/login, history,
key-value get, file URLs, and the 6/1 map request). Nothing was set and no action other than 6/1 was sent.

- `login.json`, `listV2.json`, `info.json`, `devOTCInfo.json`, `history.json`, `kv_get.json`,
  `interim_url.json`: the first exchange of each kind.
- `exchanges.jsonl`: every HTTP exchange of one first refresh (`first_refresh`), six polls 30 s apart
  (`poll_N`) and one lone `get_properties` for 4.66 (`silent_4_66`, the add-on answers
  `{"code":-1,"msg":"robot did not answer in time"}` after about 15 s). A client-side timeout is an entry with
  an `error` field instead of a response. `file` entries are map downloads: only size and sha256 are kept.
- `mqtt.jsonl`: pushes received during the run. Anything over 3000 bytes (map frames) is not kept here.
- `silent.json`: properties the robot never answers. Only 4.66 is known; the full one-by-one sweep of every
  default property was done earlier by hand and found only that one.
- `synthetic_failures.json`: replies taken from the add-on source, not recorded (503 robot not seen, offline,
  robot error, connection refused).
- `photo_synthetic.jpg`: a generated picture for the obstacle-photo path.

Scrubbed on write: device id, uid, MAC and AP BSSID, serial, names, Wi-Fi name, every LAN IP, tokens, Matter
setup codes. Fakes are fixed (`AA:BB:CC:00:00:01`, `-1000000001`, `192.0.2.10`, `Test Robot`, ...).
Map frames, map files and photos stay in the git-ignored `tests/local/` of whoever records.
