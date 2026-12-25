"""Regression tests for the medium-priority defects found in the platform audit."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import main

MP3 = Path(__file__).with_name("test_1s.mp3").read_bytes()


class TimestampTests(unittest.TestCase):
    def test_fraction_digits_are_a_decimal_fraction(self):
        self.assertAlmostEqual(main.lrc_timestamp_to_seconds("[00:12.345]"), 12.345)
        self.assertAlmostEqual(main.lrc_timestamp_to_seconds("[00:12.34]"), 12.34)
        self.assertAlmostEqual(main.lrc_timestamp_to_seconds("[00:12.5]"), 12.5)
        self.assertAlmostEqual(main.lrc_timestamp_to_seconds("[01:02]"), 62.0)

    def test_formatting_rounds_instead_of_truncating(self):
        self.assertEqual(main.seconds_to_lrc_timestamp(1.9), "[00:01.90]")
        self.assertEqual(main.seconds_to_lrc_timestamp(2.0 - 0.1), "[00:01.90]")
        self.assertEqual(main.seconds_to_lrc_timestamp(59.999), "[01:00.00]")
        self.assertEqual(main.seconds_to_lrc_timestamp(0), "[00:00.00]")

    def test_round_trip_is_stable(self):
        for hundredths in range(0, 20000, 7):
            stamp = main.seconds_to_lrc_timestamp(hundredths / 100)
            self.assertEqual(main.seconds_to_lrc_timestamp(main.lrc_timestamp_to_seconds(stamp)), stamp)

    def test_parse_keeps_lines_without_a_fraction(self):
        lines = main.parse_lrc("[ar:Artist]\n[00:01.000] one\n[01:02] two\n[00:03.50] three\n")
        self.assertEqual([line["text"] for line in lines], ["one", "two", "three"])


class LocalCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.music = Path(self.tmp.name)
        patcher = mock.patch.object(main, "MUSIC_DIR", self.music)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(main.app)
        (self.music / "song.mp3").write_bytes(MP3)


class YearValidation(LocalCase):
    def save(self, year):
        return self.client.post("/update_tags", data={"filename": "song.mp3", "title": "T", "year": year})

    def test_invalid_year_is_rejected_and_nothing_is_written(self):
        before = (self.music / "song.mp3").read_bytes()
        response = self.save("abcd")
        self.assertEqual(response.status_code, 400)
        self.assertIn("Year", response.json()["detail"])
        self.assertEqual((self.music / "song.mp3").read_bytes(), before)

    def test_valid_and_empty_years_are_saved(self):
        self.assertEqual(self.save("2024").status_code, 200)
        self.assertEqual(self.client.get("/get_tags/song.mp3").json()["year"], "2024")
        self.assertEqual(self.save("").status_code, 200)


class SyncTesterUpload(LocalCase):
    def test_non_audio_file_named_mp3_is_rejected_and_removed(self):
        before = set(Path(tempfile.gettempdir()).glob("*.mp3"))
        response = self.client.post(
            "/upload_audio", files={"audio_file": ("fake.mp3", b"not audio at all", "audio/mpeg")})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(Path(tempfile.gettempdir()).glob("*.mp3")), before)


class RangeRequests(LocalCase):
    def get(self, value):
        return self.client.get("/stream_local_audio/song.mp3", headers={"Range": value})

    def test_normal_and_open_ended_ranges(self):
        response = self.get("bytes=10-19")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, MP3[10:20])
        self.assertEqual(response.headers["content-range"], f"bytes 10-19/{len(MP3)}")
        self.assertEqual(self.get("bytes=100-").content, MP3[100:])

    def test_suffix_range_returns_the_last_bytes(self):
        response = self.get("bytes=-100")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, MP3[-100:])

    def test_unusable_ranges_get_416_not_a_crash(self):
        for value in ("bytes=abc-", f"bytes={len(MP3) + 5}-", "bytes=-", "items=0-5", "bytes=9-3"):
            response = self.get(value)
            self.assertEqual(response.status_code, 416, value)
            self.assertEqual(response.headers["content-range"], f"bytes */{len(MP3)}")

    def test_no_range_returns_the_whole_file(self):
        response = self.client.get("/stream_local_audio/song.mp3")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, MP3)


if __name__ == "__main__":
    unittest.main()


class PhantomLines(unittest.TestCase):
    """The speech model invents stock phrases over music with no singing."""

    def test_made_up_closing_line_is_dropped(self):
        segments = [{"start": 25.0, "text": "Now I am waiting"}, {"start": 30.0, "text": " Thank you."}]
        self.assertEqual([s["text"] for s in main._drop_phantom_segments(segments, 30.8)],
                         ["Now I am waiting"])

    def test_line_marked_as_not_speech_is_dropped_anywhere(self):
        segments = [{"start": 0.0, "text": "谢谢观看", "no_speech_prob": 0.9},
                    {"start": 12.0, "text": "real words"}]
        self.assertEqual(len(main._drop_phantom_segments(segments, 200)), 1)

    def test_sung_thank_you_is_kept(self):
        segments = [{"start": 10.0, "text": "Thank you", "no_speech_prob": 0.02},
                    {"start": 14.0, "text": "for the music"},
                    {"start": 60.0, "text": "Thank you", "no_speech_prob": 0.05}]
        self.assertEqual(len(main._drop_phantom_segments(segments, 200)), 3)

    def test_made_up_credits_and_captions_at_the_edges_are_dropped(self):
        segments = [{"start": 0.0, "text": "詞曲 李宗盛"},
                    {"start": 23.7, "text": "first sung line"},
                    {"start": 229.0, "text": "last sung line"},
                    {"start": 241.6, "text": "优优独播剧场——YoYo Television Series Exclusive"}]
        self.assertEqual([s["text"] for s in main._drop_phantom_segments(segments, 249)],
                         ["first sung line", "last sung line"])
        korean = [{"start": 202.0, "text": "노래 가사"}, {"start": 219.0, "text": "한글자막 by 한효정"}]
        self.assertEqual(len(main._drop_phantom_segments(korean, 221)), 1)
        english = [{"start": 1.0, "text": "real line"}, {"start": 200.0, "text": "Subtitles by the Amara.org community"}]
        self.assertEqual(len(main._drop_phantom_segments(english, 205)), 1)

    def test_a_run_of_made_up_credits_is_dropped_whole(self):
        segments = [{"start": 0.0, "text": "作詞・作曲 李宗盛"}, {"start": 2.5, "text": "曲 李宗盛"},
                    {"start": 3.4, "text": "詞曲 李宗盛"}, {"start": 3.9, "text": "作曲 李宗盛"},
                    {"start": 4.0, "text": "作词：某人"}, {"start": 23.9, "text": "first sung line"},
                    {"start": 60.0, "text": "last sung line"}]
        self.assertEqual([s["text"] for s in main._drop_phantom_segments(segments, 249)],
                         ["first sung line", "last sung line"])

    def test_a_credit_like_line_in_the_middle_is_kept(self):
        segments = [{"start": 1.0, "text": "a"}, {"start": 50.0, "text": "Please subscribe to my heart"},
                    {"start": 90.0, "text": "b"}]
        self.assertEqual(len(main._drop_phantom_segments(segments, 100)), 3)

    def test_a_single_line_is_never_dropped(self):
        self.assertEqual(len(main._drop_phantom_segments([{"start": 0.0, "text": "Thank you."}], 1.0)), 1)

    def test_ordinary_last_line_is_kept(self):
        segments = [{"start": 29.9, "text": "come home"}]
        self.assertEqual(len(main._drop_phantom_segments(segments, 30.8)), 1)


class LineStarts(unittest.TestCase):
    """A line should start where its first word is sung, not at 0:00 of an intro."""

    def test_first_line_after_an_intro_moves_to_its_first_word(self):
        segments = [{"start": 0.0, "end": 27.0, "text": "first"}, {"start": 27.8, "end": 31.0, "text": "second"}]
        result = main._start_lines_at_first_word(segments, [23.6, 24.1, 25.0, 27.9, 28.5])
        self.assertEqual([s["start"] for s in result], [23.6, 27.8])

    def test_a_start_never_moves_earlier_or_into_another_line(self):
        segments = [{"start": 10.0, "end": 12.0, "text": "a"}, {"start": 12.0, "end": 15.0, "text": "b"}]
        result = main._start_lines_at_first_word(segments, [2.0, 10.1, 13.5])
        self.assertEqual([s["start"] for s in result], [10.0, 13.5])

    def test_without_word_timing_nothing_changes(self):
        segments = [{"start": 0.0, "end": 5.0, "text": "a"}]
        self.assertEqual(main._start_lines_at_first_word(segments, [])[0]["start"], 0.0)

    def test_a_line_with_no_words_of_its_own_keeps_its_start(self):
        segments = [{"start": 0.0, "end": 5.0, "text": "a"}, {"start": 5.0, "end": 9.0, "text": "b"}]
        self.assertEqual([s["start"] for s in main._start_lines_at_first_word(segments, [6.0])], [0.0, 6.0])
