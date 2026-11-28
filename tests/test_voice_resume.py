"""Tests for restart-resume helpers (saver debounce, music payloads)."""

import unittest
from types import SimpleNamespace

from utils.voice.music_state import build_music_payload, parse_music_payload
from utils.voice.resume import ResumeSaver, key_fingerprint, run_once_after_ready


class FakeDB:
    def __init__(self):
        self.saved, self.deleted = [], []

    async def save_voice_state(self, gid, kind, channel_id, payload):
        self.saved.append((gid, kind, channel_id, payload))

    async def delete_voice_state(self, gid, kind):
        self.deleted.append((gid, kind))


class SaverTests(unittest.IsolatedAsyncioTestCase):
    async def test_debounce(self):
        clock = {"t": 100.0}
        db = FakeDB()

        async def build(gid):
            return 5, {"n": gid}

        saver = ResumeSaver(SimpleNamespace(db_manager=db), "talk", build, interval=15, clock=lambda: clock["t"])
        saver.mark(1)
        await saver.tick()
        self.assertEqual(len(db.saved), 1)
        saver.mark(1)
        clock["t"] += 5
        await saver.tick()
        self.assertEqual(len(db.saved), 1)  # too soon
        clock["t"] += 10
        await saver.tick()
        self.assertEqual(len(db.saved), 2)

    async def test_nothing_to_keep_deletes(self):
        db = FakeDB()

        async def build(gid):
            return None

        saver = ResumeSaver(SimpleNamespace(db_manager=db), "music", build)
        await saver.save(3)
        self.assertEqual(db.deleted, [(3, "music")])

    def test_fingerprint_hides_key(self):
        fp = key_fingerprint("AIzaSecret")
        self.assertEqual(len(fp), 16)
        self.assertNotIn("Secret", fp)
        self.assertIsNone(key_fingerprint(None))

    def test_run_once(self):
        bot = SimpleNamespace()
        self.assertTrue(run_once_after_ready(bot, "talk"))
        self.assertFalse(run_once_after_ready(bot, "talk"))
        self.assertTrue(run_once_after_ready(bot, "music"))


def track(title):
    return SimpleNamespace(raw_data={"encoded": f"enc-{title}", "info": {"title": title}}, extras={"requester_id": 9})


class MusicPayloadTests(unittest.TestCase):
    def test_round_trip(self):
        player = SimpleNamespace(
            current=track("now"), queue=[track("a"), track("b")], position=61000, loop_mode="queue",
            volume=80, paused=True, active_filter_key="nightcore", autoplay_until=130.0, lyrics_on=True,
        )
        booth = SimpleNamespace(id=77, channel=SimpleNamespace(id=55))
        payload = build_music_payload(player, booth, now=100.0)
        state = parse_music_payload(payload)
        self.assertEqual(state["current"]["raw"]["encoded"], "enc-now")
        self.assertEqual([q["raw"]["info"]["title"] for q in state["queue"]], ["a", "b"])
        self.assertEqual(state["position_ms"], 61000)
        self.assertEqual(state["loop_mode"], "queue")
        self.assertEqual(state["autoplay_left"], 30)
        self.assertEqual(state["booth"], {"channel_id": 55, "message_id": 77})
        self.assertEqual(state["current"]["extras"], {"requester_id": 9})

    def test_nothing_playing(self):
        self.assertIsNone(build_music_payload(SimpleNamespace(current=None, queue=[])))

    def test_bad_payload(self):
        self.assertIsNone(parse_music_payload({"current": "nope"}))
        state = parse_music_payload({"current": {"raw": {"encoded": "x"}}, "loop_mode": "weird", "volume": "x"})
        self.assertEqual(state["loop_mode"], "off")
        self.assertEqual(state["volume"], 100)


if __name__ == "__main__":
    unittest.main()
