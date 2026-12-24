import fcntl
import io
import tempfile
import threading
import time
import unittest
from unittest import mock

from test_model_cache import ModelCacheTests


class FakeSegment:
    def __init__(self, index):
        self.start, self.end, self.text = index * 30.0, index * 30.0 + 30.0, f"window {index}"
        self.compression_ratio, self.avg_logprob = 1.0, -0.3
        self.seek, self.tokens = 0, []


class SteppingModel:
    """Each segment step blocks until the test lets it run, like one 30 s decoding window."""

    def __init__(self, name, log, windows=3, gate=None):
        self.name, self.log, self.windows, self.gate = name, log, windows, gate

    def transcribe(self, path, **kwargs):
        def segments():
            for index in range(self.windows):
                if self.gate:
                    self.gate.wait(5)
                    self.gate.clear()
                self.log.append(f"{self.name}:{index}")
                yield FakeSegment(index)

        return segments(), type("Info", (), {"duration": self.windows * 30.0, "language": "en"})()


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        loader = ModelCacheTests("setUp")
        loader.setUp()
        self.app = loader.app
        self.app.CHECK_WINDOW = ""
        lock = tempfile.NamedTemporaryFile()
        self.addCleanup(lock.close)
        self.app.HEAVY_LOCK = lock.name
        self.app.NORMAL_URL = "http://127.0.0.1:1"
        self.log = []
        self.gate = threading.Event()
        models = {
            "base": SteppingModel("background", self.log, windows=4, gate=self.gate),
            "large-v3-turbo": SteppingModel("interactive", self.log, windows=2),
        }
        self.app.acquire_model = lambda name: models[name]
        self.app.release_model = lambda name: None

    def test_the_quiet_time_follows_the_clock(self):
        self.app.CHECK_WINDOW = "07:00-07:30"
        for clock, on in (("06:59", False), ("07:00", True), ("07:29", True), ("07:30", False)):
            with mock.patch.object(self.app.time, "strftime", return_value=clock):
                self.assertIs(self.app.quiet_time(), on, clock)

    def test_background_work_waits_for_the_end_of_the_quiet_time(self):
        inside, ran = [True], []
        self.app.quiet_time = lambda: inside[0]

        def work(priority):
            with self.app.scheduler.turn(priority):
                ran.append(priority)

        background = threading.Thread(target=work, args=("background",))
        background.start()
        background.join(0.3)
        work("interactive")
        self.assertEqual(ran, ["interactive"])
        inside[0] = False
        background.join(3)
        self.assertEqual(ran, ["interactive", "background"])

    def test_the_large_model_reads_only_in_the_quiet_time(self):
        self.app.quiet_time = lambda: False
        with self.assertRaises(self.app.HTTPException) as refused:
            self.app.require_check_may_run("large-v3-turbo")
        self.assertEqual(refused.exception.detail, "check_outside_window")

    def test_an_interactive_request_runs_between_background_windows(self):
        results = {}
        background = threading.Thread(target=lambda: results.setdefault(
            "background", self.app.transcribe_media("base", "episode.mp3", None, 1, "background")))
        background.start()
        self.gate.set()  # background decodes window 0
        while "background:0" not in self.log:
            time.sleep(0.01)

        interactive = threading.Thread(target=lambda: results.setdefault(
            "interactive", self.app.transcribe_media("large-v3-turbo", "call.webm", "en", 1, "interactive")))
        interactive.start()
        while self.app.scheduler.interactive_waiting == 0 and not self.log[1:]:
            time.sleep(0.01)
        self.gate.set()  # background window 1 was already waiting for its turn or runs now
        interactive.join(5)
        for _ in range(4):
            self.gate.set()
            time.sleep(0.02)
        background.join(5)

        self.assertFalse(interactive.is_alive())
        self.assertFalse(background.is_alive())
        first_interactive = self.log.index("interactive:0")
        self.assertLessEqual(first_interactive, 2, self.log)
        self.assertEqual(self.log.index("interactive:1"), first_interactive + 1, self.log)
        self.assertEqual(len(results["background"][0]), 4)
        self.assertEqual(len(results["interactive"][0]), 2)

    def test_an_interactive_request_takes_one_turn_for_the_whole_file(self):
        segments, info = self.app.transcribe_media("large-v3-turbo", "call.webm", "en", 1, "interactive")
        self.assertEqual([s.text for s in segments], ["window 0", "window 1"])
        self.assertFalse(self.app.scheduler.busy)

    def test_a_check_waits_while_interactive_requests_are_recent(self):
        self.app.CHECK_QUIET_SECONDS = 0.3
        self.app.transcribe_media("large-v3-turbo", "call.webm", "en", 1, "interactive")
        started = time.monotonic()
        self.app.transcribe_media("large-v3-turbo", "video.mp3", "de", 1, "check")
        self.assertGreaterEqual(time.monotonic() - started, 0.3)

    def read_check(self):
        try:
            self.app.transcribe_media("large-v3-turbo", "video.mp3", "de", 1, "check")
        except self.app.HTTPException as refused:
            return refused.detail
        return "read"

    def test_a_check_needs_room_for_its_model_and_the_normal_service_at_its_peak(self):
        self.app._normal_reserve_mb = lambda: 1000.0
        self.app._available_mb = lambda: self.app.CHECK_MIN_AVAILABLE_MB + 999.0
        self.assertEqual(self.read_check(), "check_memory")
        self.app._available_mb = lambda: self.app.CHECK_MIN_AVAILABLE_MB + 1000.0
        self.assertEqual(self.read_check(), "read")

    def test_a_check_never_runs_beside_song_analysis_and_keeps_it_out_while_loaded(self):
        with open(self.app.HEAVY_LOCK) as song:
            fcntl.flock(song, fcntl.LOCK_EX)
            self.assertEqual(self.read_check(), "check_song_analysis")
        self.assertEqual(self.read_check(), "read")
        with open(self.app.HEAVY_LOCK) as song, self.assertRaises(OSError):
            fcntl.flock(song, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_a_stream_that_starts_stops_the_reading(self):
        answers = iter([False, True])
        self.app._live = lambda: next(answers)
        self.assertEqual(self.read_check(), "check_live_stream")
        self.assertEqual(self.log, ["interactive:0"])
        self.assertFalse(self.app.scheduler.busy)

    def test_a_recent_interactive_request_means_live_in_the_check_unit_too(self):
        self.app.CHECK_QUIET_SECONDS = 0.0
        states = iter([{"interactive_age": 25.0}, {"interactive_age": 300.0, "interactive_waiting": 0}])
        real = self.app.urllib.request.urlopen
        self.addCleanup(setattr, self.app.urllib.request, "urlopen", real)
        self.app.urllib.request.urlopen = lambda *args, **kwargs: io.BytesIO(self.app.json.dumps(next(states)).encode())
        self.assertEqual((self.app._live(), self.app._live()), (True, False))

    def test_the_check_unit_loads_its_model_without_holding_the_request(self):
        self.app.CHECK_WORKER = True
        release = threading.Event()

        def load(name):
            release.wait(5)
            self.app._models[name] = True

        self.app._load = load
        self.assertEqual((self.read_check(), self.read_check()), ("check_loading", "check_loading"))
        release.set()
        self.app._loading.join(5)
        self.assertEqual(self.read_check(), "read")

    def test_the_forwarding_service_answers_at_once_when_it_is_not_quiet(self):
        self.app.CHECK_URL = "http://127.0.0.1:1"
        self.app.CHECK_WAIT_SECONDS = 0.1
        self.app.forward_check = lambda *args: self.fail("not quiet")
        upload = type("Upload", (), {"filename": "piece.mp3", "file": io.BytesIO(b"audio")})()
        with self.app.scheduler.turn("background"), self.assertRaises(self.app.HTTPException):
            self.app.transcribe(upload, "high", "de", "check", None)

    def test_the_service_forwards_a_check_without_loading_a_model_or_holding_a_turn(self):
        self.app.CHECK_URL = "http://127.0.0.1:1"
        self.app.acquire_model = lambda name: self.fail("the large model is for the check unit")
        sent = []
        self.app.forward_check = lambda path, name, fields: sent.append((name, fields, self.app.scheduler.busy)) or {"text": "x"}
        upload = type("Upload", (), {"filename": "piece.mp3", "file": io.BytesIO(b"audio")})()
        self.assertEqual(self.app.transcribe(upload, "high", "de", "check", "Ripple"), {"text": "x"})
        self.assertEqual(sent, [("audio.mp3", {"level": "high", "language": "de", "priority": "check", "hotwords": "Ripple"}, False)])

    def test_a_dead_check_unit_fails_only_the_check(self):
        self.app.CHECK_URL = "http://127.0.0.1:1"
        with tempfile.NamedTemporaryFile() as piece, self.assertRaises(Exception) as raised:
            self.app.forward_check(piece.name, "a.mp3", {"priority": "check"})
        self.assertIsInstance(raised.exception.__cause__, OSError)

    def test_health_says_what_is_in_work_and_when_the_last_interactive_request_ended(self):
        scheduler = self.app.scheduler
        self.assertIsNone(self.app.health()["interactive_age"])
        with scheduler.turn("background"):
            self.assertEqual(self.app.health()["in_work"], "background")
        self.assertIsNone(self.app.health()["interactive_age"])
        with scheduler.turn("interactive"):
            self.assertEqual(self.app.health()["in_work"], "interactive")
        health = self.app.health()
        self.assertIsNone(health["in_work"])
        self.assertLess(health["interactive_age"], 5)


class LiveTests(unittest.TestCase):
    """A short interactive piece: one decode, or two when the first loops or is unsure."""

    def setUp(self):
        loader = ModelCacheTests("setUp")
        loader.setUp()
        self.app = loader.app

    def run_live(self, duration, *answers):
        calls, waiting = [], list(answers)

        class Model:
            def transcribe(self, path, **kwargs):
                calls.append(kwargs)
                segments = []
                for ratio, logprob, text in waiting.pop(0) if waiting else []:
                    segment = FakeSegment(0)
                    segment.compression_ratio, segment.avg_logprob, segment.text = ratio, logprob, text
                    segments.append(segment)
                return iter(segments), type("Info", (), {"duration": duration})()

        segments, _ = self.app.transcribe_live(Model(), "piece.wav", "Ripple", {"language": "de"})
        return [segment.text for segment in segments], calls

    def test_fast_speech_that_fills_the_limit_is_read_the_old_way(self):
        calls = []

        class Model:
            def transcribe(self, path, **kwargs):
                calls.append(kwargs)
                segments = [FakeSegment(0), FakeSegment(1)]
                for segment in segments:
                    segment.tokens = [0] * 96
                return iter(segments), type("Info", (), {"duration": 25.0})()

        self.app.transcribe_live(Model(), "piece.wav", "Ripple", {"language": "de"})
        self.assertEqual(len(calls), 2)
        self.assertNotIn("max_new_tokens", calls[1])
        self.assertNotIn("temperature", calls[1])

    def test_a_request_without_hotwords_is_read_as_before(self):
        calls = []

        class Model:
            def transcribe(self, path, **kwargs):
                calls.append(kwargs)
                return iter([]), type("Info", (), {"duration": 20.0, "language": "de"})()

        self.app.acquire_model = lambda name: Model()
        self.app.transcribe_media("small", "voice.ogg", "de", 1, "interactive")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("max_new_tokens", calls[0])
        self.assertNotIn("temperature", calls[0])

    def test_ordinary_speech_is_decoded_once(self):
        texts, calls = self.run_live(28.0, [(1.6, -0.3, "Bitcoin")])
        self.assertEqual((texts, len(calls), calls[0]["hotwords"], calls[0]["temperature"]), (["Bitcoin"], 1, "Ripple", [0.0]))

    def test_a_loop_is_read_once_more_without_the_hotwords(self):
        texts, calls = self.run_live(28.0, [(23.4, -0.2, "QQQ, QQQ")], [(1.6, -0.4, "Widerstand"), (9.0, -0.2, "Gold, Gold")])
        self.assertEqual((texts, len(calls), calls[1].get("hotwords"), calls[1]["repetition_penalty"]),
                         (["Widerstand"], 2, None, 1.15))

    def test_an_unsure_piece_gets_the_same_second_reading(self):
        texts, calls = self.run_live(28.0, [(0.6, -1.8, "und auch die")], [(1.6, -0.4, "hat BTC dieses Hoch")])
        self.assertEqual((texts, len(calls), calls[1].get("hotwords")), (["hat BTC dieses Hoch"], 2, None))

    def test_the_first_words_stay_when_the_second_reading_has_none(self):
        texts, _ = self.run_live(28.0, [(0.6, -1.8, "und so")], [(9.0, -0.2, "Gold, Gold")])
        self.assertEqual(texts, ["und so"])

    def test_a_long_recording_keeps_the_librarys_own_fallback(self):
        _, calls = self.run_live(600.0, [], [(1.6, -0.3, "x")])
        self.assertEqual(sorted(calls[1]), ["hotwords", "language"])


if __name__ == "__main__":
    unittest.main()
