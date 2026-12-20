# Offline tests for the MOVA Local mode

Everything runs against a fake add-on on loopback (a test CA made at run time, an HTTPS API and a small MQTT
broker, replaying `tests/fixtures/addon-0.3.20`). No robot, no add-on, no vendor cloud. `net_guard` fails any
lookup or connection to a host other than the configured one.

Set up once (needs Python 3.14):

    uv venv --python 3.14 /path/to/venv
    uv pip install --python /path/to/venv/bin/python pytest-homeassistant-custom-component \
        PyTurboJPEG numpy pycryptodome python-miio mini-racer paho-mqtt

Run the suite from the repository root (about 50 s):

    timeout 600 /path/to/venv/bin/python -m pytest tests

One file or test: add `tests/test_local_protocol.py` or `-k name`. The outbound inventory pin
(`tests/outbound_inventory.pin`) is the rebase gate: when it changes, explain every line, then
`UPDATE_PIN=1 pytest tests/test_inventory.py`.

`tests/recorder/record_addon.py` records new fixtures from a live add-on (read-only, docked robot only).
