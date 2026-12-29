"""Offline tests for the uptime / hidden-connection counter in pi/rxwatch.py,
using sequence numbers captured from the receiver on Dec 25 2026."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import rxwatch  # noqa: E402

H = 57600


class CounterTest(unittest.TestCase):
    def feed(self, *rows):
        c, out = rxwatch.Counter(), []
        for t, isn in rows:
            out += c.feed(t, isn)
        return c, out

    def test_real_release_shows_eight_hidden_connections(self):
        c, out = self.feed((H - 138, 4956373), (H - 78, 5025269 - 34508 + 34508),
                           (H - 18, 5059897), (H + 16, 5371882))
        self.assertIn(("hidden", {"n": 8, "since_s": 34}), out)

    def test_steady_probes_are_silent_and_give_uptime(self):
        c, out = self.feed((0, 4752569), (60, 4786235), (120, 4820021), (181, 4853929))
        self.assertEqual([k for k, _ in out], ["uptime"])
        self.assertAlmostEqual(c.ticks[1] / 2, 16954, delta=2)

    def test_restart_is_reported(self):
        _, out = self.feed((0, 4752569), (60, 4786235), (120, 900))
        self.assertEqual(out[-1][0], "boot")

    def test_lost_time_is_reported(self):
        _, out = self.feed((0, 0), (60, 34000), (120, 34000 + 33000))
        self.assertEqual(out[-1], ("ticks", {"lost_s": 560.0}))


if __name__ == "__main__":
    unittest.main()
