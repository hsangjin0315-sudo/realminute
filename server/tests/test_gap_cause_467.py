"""Regression test for issue #467: >500-chunk network outage mislabelled unknown."""
import unittest

from realminute.recording import audio_gap_cause, clean_gap_evidence


class GapCauseLargeOutageTest(unittest.TestCase):
    def test_600_chunk_outage_classified_network_after_stop_cleaning(self):
        missing = list(range(600))
        evidence = clean_gap_evidence({"send_failures": list(range(600))})
        kind, label, _ = audio_gap_cause(missing, evidence, [], [])
        self.assertEqual(kind, "network")
        self.assertIn("네트워크", label)

    def test_600_chunk_outage_mid_meeting_gap(self):
        missing = list(range(300, 900))
        evidence = clean_gap_evidence({"send_failures": list(range(300, 900))})
        kind, label, _ = audio_gap_cause(missing, evidence, [], [])
        self.assertEqual(kind, "network")
        self.assertIn("네트워크", label)

    def test_partial_report_stays_unknown(self):
        # Only half the missing chunks reported: must not claim network.
        missing = list(range(600))
        evidence = clean_gap_evidence({"send_failures": list(range(300))})
        kind, label, _ = audio_gap_cause(missing, evidence, [], [])
        self.assertEqual(kind, "unknown")
        self.assertIn("원인 미상", label)


if __name__ == "__main__":
    unittest.main()
