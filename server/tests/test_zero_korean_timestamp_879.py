import unittest

from realminute.transcribe import parse_time_to_seconds, parse_timestamped_notes


class TestZeroKoreanTimestamp879(unittest.TestCase):
    def test_zero_korean_durations_parse_to_zero(self):
        self.assertEqual(parse_time_to_seconds("0초"), 0.0)
        self.assertEqual(parse_time_to_seconds("0분"), 0.0)
        self.assertEqual(parse_time_to_seconds("0시간"), 0.0)
        self.assertEqual(parse_time_to_seconds("0분 0초"), 0.0)

    def test_zero_korean_memo_keeps_timestamp(self):
        notes = parse_timestamped_notes("[0초] 시작 알림")
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["seconds"], 0.0)
        self.assertEqual(notes[0]["time_formatted"], "00:00")
        self.assertEqual(notes[0]["note"], "시작 알림")

    def test_empty_and_invalid_still_parse_to_none(self):
        self.assertIsNone(parse_time_to_seconds(""))
        self.assertIsNone(parse_time_to_seconds("   "))
        self.assertIsNone(parse_time_to_seconds("알림"))
        self.assertEqual(parse_time_to_seconds("00:00"), 0.0)
        self.assertEqual(parse_time_to_seconds("14분 20초"), 860.0)


if __name__ == "__main__":
    unittest.main()
