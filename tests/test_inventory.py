"""Rebase gate: the outbound inventory must match the pin (design §5, step 2).

A change here is not a test failure to wave through: the reviewer reads the upstream diff for every new line.
"""

import os

from tests.inventory import PIN, inventory


def test_outbound_inventory_matches_the_pin():
    current = "\n".join(inventory()) + "\n"
    if os.environ.get("UPDATE_PIN"):
        PIN.write_text(current)
    pinned = PIN.read_text()
    assert current == pinned, "outbound inventory changed; the reviewer explains every difference, then UPDATE_PIN=1"
