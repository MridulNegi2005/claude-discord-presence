import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import presence as p

NOON = datetime(2026, 12, 22, 12).timestamp()


class Clock:
    """A wall clock and an awake clock that move together, or apart during sleep."""

    def __init__(self, wall=NOON, awake=5000.0):
        self.wall, self.awake = wall, awake

    def run(self, seconds):
        self.wall += seconds
        self.awake += seconds

    def sleep(self, seconds):
        self.wall += seconds


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.clock = Clock()
        for target, value in ((p.time, "time"), (p, "awake_clock")):
            read = (lambda: self.clock.wall) if value == "time" else (lambda: self.clock.awake)
            patch = mock.patch.object(target, value, read)
            patch.start()
            self.addCleanup(patch.stop)

    def path(self, *parts):
        return os.path.join(self.dir, *parts)


class TodayTimeTest(Base):
    def open(self, app_start=None):
        return p.TodayTime(self.path("time-today"), app_start or self.clock.wall)

    def use(self, today, seconds):
        for _ in range(seconds // 2):
            self.clock.run(2)
            today.tick(True)
        today.save()

    def test_continues_after_the_app_was_closed(self):
        self.use(self.open(), 3600)
        self.clock.run(6 * 3600)
        evening = self.open()
        self.assertAlmostEqual(evening.total, 3600, delta=1)
        self.assertAlmostEqual(self.clock.wall - evening.start(), 3600, delta=1)

    def test_does_not_count_sleep(self):
        today = self.open()
        self.use(today, 600)
        self.clock.sleep(3 * 3600)
        self.use(today, 600)
        self.assertAlmostEqual(today.total, 1200, delta=2)
        self.assertAlmostEqual(self.clock.wall - today.start(), 1200, delta=3)

    def test_counts_background_time_without_a_helper_but_not_its_sleep(self):
        app = self.clock.wall
        self.use(self.open(app), 600)
        self.clock.run(1000)
        self.clock.sleep(5000)
        self.assertAlmostEqual(self.open(app).total, 1600, delta=1)

    def test_restart_of_the_computer(self):
        self.use(self.open(), 600)
        self.clock.wall += 4000
        self.clock.awake = 100.0
        self.assertAlmostEqual(self.open(self.clock.wall - 40).total, 640, delta=1)

    def test_midnight_starts_from_zero(self):
        self.clock.wall = datetime(2026, 12, 22, 23, 59, 50).timestamp()
        today = self.open()
        self.use(today, 20)
        self.assertAlmostEqual(today.total, 10, delta=2)

    def test_start_is_stable_while_running(self):
        today = self.open()
        starts = set()
        for _ in range(500):
            self.clock.run(2.013)
            today.tick(True)
            starts.add(today.start())
        self.assertEqual(len(starts), 1)


class SessionsTest(Base):
    def beat(self, name="a", **extra):
        with open(self.path(f"{name}.json"), "w") as f:
            json.dump({"sessionId": name, "heartbeat": self.clock.wall * 1000, **extra}, f)

    def test_chat_stays_after_sleep(self):
        chats = p.Sessions(self.dir)
        self.beat()
        self.assertEqual(len(chats.poll()), 1)
        self.clock.sleep(8 * 3600)
        self.assertEqual(len(chats.poll()), 1)
        self.assertFalse(chats.are_gone())

    def test_stale_and_closed_chats_go(self):
        chats = p.Sessions(self.dir)
        self.beat()
        self.beat("b", closed=True)
        self.assertEqual(len(chats.poll()), 1)
        for _ in range(100):
            self.clock.run(2)
            chats.poll()
        self.assertEqual(chats.poll(), [])
        for _ in range(100):
            self.clock.run(2)
            chats.poll()
        self.assertTrue(chats.are_gone())

    def test_half_written_file_keeps_the_last_chat(self):
        chats = p.Sessions(self.dir)
        self.beat()
        chats.poll()
        with open(self.path("a.json"), "w") as f:
            f.write('{"sess')
        self.assertEqual(chats.poll()[0]["sessionId"], "a")

    def test_bad_values_do_not_crash(self):
        self.beat(heartbeat=None)
        self.assertEqual(p.Sessions(self.dir).poll(), [])


class DataTest(Base):
    def test_private(self):
        os.mkdir(self.path("private"))
        self.assertFalse(p.is_private(self.dir, "a"))
        for text, hidden in (("on", True), ("off", False), ("", True)):
            with open(self.path("private", "a"), "w") as f:
                f.write(text)
            self.assertEqual(p.is_private(self.dir, "a"), hidden)

    def test_private_card_has_no_title_line(self):
        shown = p.build_activity({"state": "idle"}, "Secret", 5, "x", 1)
        hidden = p.build_activity({"state": "idle"}, None, 5, "x", 1, hide_title=True)
        self.assertEqual(shown["details"], "Secret")
        self.assertNotIn("details", hidden)
        self.assertEqual(hidden["state"], shown["state"])

    def test_title_reads_only_new_lines(self):
        os.mkdir(self.path("proj"))
        file = self.path("proj", "a.jsonl")
        titles = p.Titles(self.dir)
        with open(file, "w") as f:
            f.write('{"type":"ai-title","aiTitle":"First"}\n{"type":"custom-ti')
        self.assertEqual(titles.get("a"), "First")
        with open(file, "a") as f:
            f.write('tle","customTitle":"Mine"}\n{"type":"ai-title","aiTitle":"Second"}\n')
        self.assertEqual(titles.get("a"), "Mine")

    def test_tokens_leave_out_cache_reads(self):
        tokens = p.TodayTokens(self.dir)
        row = {"type": "assistant", "timestamp": datetime.fromtimestamp(NOON).astimezone().isoformat(),
               "message": {"id": "m", "usage": {"input_tokens": 1, "output_tokens": 20,
                                                "cache_creation_input_tokens": 300, "cache_read_input_tokens": 9999}}}
        tokens.add(json.dumps(row).encode(), NOON - 60)
        tokens.add(json.dumps(row).encode(), NOON - 60)
        self.assertEqual(tokens.total, 321)


if __name__ == "__main__":
    unittest.main()
