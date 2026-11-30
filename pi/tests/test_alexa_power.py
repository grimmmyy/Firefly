"""Offline tests for the Alexa receiver on/off command in pi/alexa_local.py."""
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import alexa_local  # noqa: E402


class Power(unittest.TestCase):
    def setUp(self):
        self.calls, self.failures, self.delay = [], 0, 0.0
        real = alexa_local.api
        self.addCleanup(setattr, alexa_local, "api", real)

        def api(path, **q):
            self.calls.append((path, q.get("on")))
            time.sleep(self.delay)
            if self.failures:
                self.failures -= 1
                raise OSError("receiver busy")
            return {}
        alexa_local.api = api
        alexa_local._power_done[:] = [None, 0.0]

    def sent(self):
        return [on for path, on in self.calls if path == "receiver/power"]

    def test_alexas_double_on_is_sent_once(self):
        alexa_local.receiver_set(on=True)
        alexa_local.receiver_set(on=True, bri=254)
        self.assertEqual(self.calls, [("receiver/power", "1"), ("follow", "1")])

    def test_repeat_arriving_while_the_first_runs_is_sent_once(self):
        self.delay = 0.2
        t = threading.Thread(target=alexa_local.receiver_set, kwargs={"on": True})
        t.start()
        time.sleep(0.05)
        alexa_local.receiver_set(on=True, bri=254)
        t.join()
        self.assertEqual(self.sent(), ["1"])

    def test_retry_after_a_failure_goes_through(self):
        self.failures = 1
        with self.assertRaises(OSError):
            alexa_local.receiver_set(on=True)
        alexa_local.receiver_set(on=True)
        self.assertEqual(self.sent(), ["1", "1"])

    def test_off_and_on_again_are_not_repeats(self):
        for on in (True, False, True):
            alexa_local.receiver_set(on=on)
        self.assertEqual(self.sent(), ["1", "0", "1"])

    def test_failed_off_does_not_hide_the_next_on(self):
        alexa_local.receiver_set(on=True)
        self.failures = 1
        with self.assertRaises(OSError):
            alexa_local.receiver_set(on=False)
        alexa_local.receiver_set(on=True)
        self.assertEqual(self.sent(), ["1", "0", "1"])

    def test_same_command_later_is_sent_again(self):
        alexa_local.receiver_set(on=True)
        alexa_local._power_done[1] -= alexa_local.REPEAT_S + 1
        alexa_local.receiver_set(on=True)
        self.assertEqual(self.sent(), ["1", "1"])


if __name__ == "__main__":
    unittest.main()
