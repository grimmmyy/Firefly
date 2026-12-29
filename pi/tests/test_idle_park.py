"""Offline tests: the bridge must not wake an idle receiver, and parks one left on."""
import ast
import os
import tempfile
import time
import unittest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "spotcast.py")


class Stop(BaseException):
    pass


def load(*names, **g):
    with open(SRC, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    assert len(tree.body) == len(names)
    exec(compile(tree, SRC, "exec"), g)
    return g


class Log:
    def info(self, *a):
        pass


class Rest(unittest.TestCase):
    def test_start_up_does_not_fake_a_sound(self):
        n = [0]

        class T:
            time = staticmethod(time.time)

            @staticmethod
            def sleep(_):
                n[0] += 1
                if n[0] > 2:
                    raise Stop
        activity = {"last_sound": 0.0}
        slots = type("S", (), {"slots": []})
        hub = type("H", (), {"count": staticmethod(lambda: 0)})
        g = load("stream_rest", time=T, activity=activity, health={"started": time.time()},
                 slots=slots, wav_hub=hub, STREAM_IDLE_STOP_S=120, log=Log())
        with self.assertRaises(Stop):
            g["stream_rest"]()
        self.assertEqual(activity["last_sound"], 0.0)


class Park(unittest.TestCase):
    def setUp(self):
        self.sent, self.rx, self.state, self.idle = [], ("On", "PC"), "STOPPED", True
        self.activity = {"last_sound": 0.0}
        self.g = load("park_idle_receiver", time=time, _park={"since": None},
                      IDLE_HANDBACK_MIN=20, activity=self.activity, log=Log(),
                      receiver_status=lambda: self.rx, bridge_idle=lambda: self.idle,
                      transport_state=lambda: (self.state, ""), invalidate_basic=lambda: None,
                      ync=self.sent.append, event=lambda *a, **k: None)
        self.park = self.g["park_idle_receiver"]

    def test_parks_after_the_idle_time_only(self):
        self.assertFalse(self.park(1000))
        self.assertFalse(self.park(1000 + 19 * 60))
        self.assertTrue(self.park(1000 + 21 * 60))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Standby", self.sent[0])

    def test_leaves_other_inputs_and_standby_alone(self):
        for rx in (("On", "TUNER"), ("Standby", "PC"), (None, None)):
            self.rx = rx
            self.park(1000)
            self.assertFalse(self.park(9000))
        self.assertEqual(self.sent, [])

    def test_leaves_direct_casts_and_unknown_state_alone(self):
        for s in ("PLAYING", "TRANSITIONING", None):
            self.g["_park"]["since"] = None
            self.state = s
            self.park(1000)
            self.assertFalse(self.park(9000))
        self.assertEqual(self.sent, [])

    def test_recent_sound_or_playing_postpones(self):
        self.park(1000)
        self.activity["last_sound"] = 2000
        self.assertFalse(self.park(2500))
        self.idle = False
        self.assertFalse(self.park(9000))
        self.idle = True
        self.assertFalse(self.park(9100))        # timer started over
        self.assertEqual(self.sent, [])


class Handback(unittest.TestCase):
    def run_once(self, park):
        n, sent = [0], []

        class T:
            time = staticmethod(lambda: 10000.0)

            @staticmethod
            def sleep(_):
                n[0] += 1
                if n[0] > 1:
                    raise Stop
        g = load("idle_handback", time=T, slots=type("S", (), {"slots": []}),
                 activity={"last_sound": 5000.0}, PARK_IDLE=park, IDLE_HANDBACK_MIN=20,
                 health={"handed_back": False, "last_playing": 5000.0},
                 prev_receiver={"saved": True, "power": "On", "input": "TUNER"},
                 receiver_status=lambda: ("On", "PC"), soap=lambda *a: None, ync=sent.append,
                 invalidate_basic=lambda: None, log=Log(), event=lambda *a, **k: None,
                 follow=type("F", (), {"off": staticmethod(lambda _: None)}))
        with self.assertRaises(Stop):
            g["idle_handback"]()
        return sent

    def test_goes_to_standby_not_back_to_an_idle_radio(self):
        sent = self.run_once(True)
        self.assertEqual(len(sent), 1)
        self.assertIn("Standby", sent[0])

    def test_restores_the_input_when_parking_is_off(self):
        self.assertIn("TUNER", self.run_once(False)[0])


class SleepGuard(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.file = os.path.join(self.dir.name, "guard")
        self.cur, self.puts, self.power, self.fail = "Off", [], "On", None
        self.g = load("sleep_guard_step", "set_rx_sleep", time=time, SLEEP_REWIND_S=600,
                      SLEEP_GUARD_FILE=self.file, log=Log(), event=lambda *a, **k: None,
                      receiver_status=lambda: (self.power, "PC"), ync=self.ync)
        self.step = self.g["sleep_guard_step"]

    def ync(self, xml):
        val = xml.split("<Sleep>")[1].split("<")[0]
        if val == "GetParam":
            return f'<YAMAHA_AV rsp="GET" RC="0"><Sleep>{self.cur}</Sleep>'.encode()
        if val == self.fail:
            raise OSError("frozen")
        self.puts.append(val)
        self.cur = val
        return b'<YAMAHA_AV rsp="PUT" RC="0"><Sleep></Sleep>'

    def test_arms_then_rewinds_only_when_due(self):
        self.assertTrue(self.step(10000))
        self.assertFalse(self.step(10500))
        self.assertTrue(self.step(10601))
        self.assertEqual(self.puts, ["120 min", "Off", "120 min"])

    def test_leaves_a_persons_timer_alone(self):
        for v in ("30 min", "120 min"):          # nothing armed by us yet
            self.cur = v
            self.assertFalse(self.step(10000))
        self.cur = "Off"
        self.step(10000)
        self.cur = "60 min"                      # changed on the remote
        self.assertFalse(self.step(10700))
        self.assertEqual(self.puts, ["120 min"])

    def test_standby_is_left_alone(self):
        self.power = "Standby"
        self.assertFalse(self.step(10000))
        self.assertEqual(self.puts, [])

    def test_half_done_arming_is_retried_and_still_ours(self):
        self.step(10000)
        self.fail = "120 min"
        with self.assertRaises(OSError):
            self.step(10700)
        self.assertEqual(self.cur, "Off")
        self.fail = None
        self.assertTrue(self.step(10760))
        self.cur = "120 min"                     # took effect but the reply was lost
        with open(self.file, "w") as f:
            f.write(str(11400 - 600))
        self.assertTrue(self.step(11400))


if __name__ == "__main__":
    unittest.main()
