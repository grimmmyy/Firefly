"""Offline tests for which receiver address the bridge settles on at start.

spotcast.py starts audio services when imported, so these tests compile just the
address functions from it and run them against a fake receiver.
"""
import ast
import ipaddress
import os
import tempfile
import unittest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "spotcast.py")
NAMES = ("save_receiver", "saved_receiver", "locate_receiver_at_start")
CONFIGURED, MOVED, OTHER = "192.168.1.7", "192.168.1.8", "192.168.1.9"


class Start(unittest.TestCase):
    def setUp(self):
        with open(SRC, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        tree.body = [n for n in tree.body
                     if isinstance(n, ast.FunctionDef) and n.name in NAMES]
        self.assertEqual(len(tree.body), len(NAMES))
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.file = os.path.join(d.name, "receiver_ip")
        self.alive, self.found = set(), None
        g = self.g = {"ipaddress": ipaddress, "RECEIVER_FILE": self.file,
                      "RECEIVER": CONFIGURED,
                      "_ync_alive": lambda ip: ip in self.alive,
                      "discover_receiver": lambda: self.found}
        exec(compile(tree, SRC, "exec"), g)

        def set_receiver(ip, why=""):        # as in spotcast.py: no-op if unchanged
            if ip and ip != g["RECEIVER"]:
                g["RECEIVER"] = ip
                g["save_receiver"](ip)
        g["set_receiver"] = set_receiver

    def start(self, saved=None):
        if saved is not None:
            with open(self.file, "w") as f:
                f.write(saved)
        self.g["locate_receiver_at_start"]()
        return self.g["RECEIVER"]

    def test_frozen_after_a_move_keeps_the_saved_address(self):
        self.assertEqual(self.start(saved=MOVED), MOVED)
        self.assertEqual(self.g["saved_receiver"](), MOVED)

    def test_configured_address_answering_replaces_a_stale_record(self):
        self.alive = {CONFIGURED}
        self.assertEqual(self.start(saved=MOVED), CONFIGURED)
        self.assertEqual(self.g["saved_receiver"](), CONFIGURED)

    def test_saved_address_answering_wins(self):
        self.alive = {MOVED}
        self.assertEqual(self.start(saved=MOVED), MOVED)

    def test_discovery_beats_a_silent_saved_address(self):
        self.found = OTHER
        self.assertEqual(self.start(saved=MOVED), OTHER)
        self.assertEqual(self.g["saved_receiver"](), OTHER)

    def test_discovery_of_the_configured_address_updates_the_record(self):
        self.found = CONFIGURED
        self.assertEqual(self.start(saved=MOVED), CONFIGURED)
        self.assertEqual(self.g["saved_receiver"](), CONFIGURED)

    def test_no_or_damaged_record_keeps_the_configured_address(self):
        self.assertEqual(self.start(), CONFIGURED)
        self.assertEqual(self.start(saved="not an address"), CONFIGURED)


if __name__ == "__main__":
    unittest.main()
