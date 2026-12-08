import unittest
from datetime import datetime, timedelta

from app.routes.main import _parse_time_range


class TimeRangeFilterTests(unittest.TestCase):
    def test_default_is_seven_days(self):
        before = datetime.utcnow()
        key, label, desc, cutoff = _parse_time_range(None)
        after = datetime.utcnow()

        self.assertEqual(key, "7d")
        self.assertEqual(label, "7 Days")
        self.assertEqual(desc, "Last 7 days")
        self.assertIsNotNone(cutoff)
        self.assertGreaterEqual(cutoff, before - timedelta(days=7, seconds=1))
        self.assertLessEqual(cutoff, after - timedelta(days=7) + timedelta(seconds=1))

    def test_invalid_range_falls_back_to_default(self):
        key, label, desc, cutoff = _parse_time_range("bogus")
        self.assertEqual(key, "7d")
        self.assertEqual(label, "7 Days")
        self.assertEqual(desc, "Last 7 days")
        self.assertIsNotNone(cutoff)

    def test_all_time_returns_no_cutoff(self):
        key, label, desc, cutoff = _parse_time_range("all")
        self.assertEqual(key, "all")
        self.assertEqual(label, "All Time")
        self.assertEqual(desc, "All time")
        self.assertIsNone(cutoff)

    def test_supported_windows_parse_cleanly(self):
        for raw, expected_key, expected_days in [
            ("24h", "24h", 1),
            ("30d", "30d", 30),
            ("90d", "90d", 90),
        ]:
            key, _label, _desc, cutoff = _parse_time_range(raw)
            self.assertEqual(key, expected_key)
            self.assertIsNotNone(cutoff)
            delta = datetime.utcnow() - cutoff
            self.assertAlmostEqual(delta.total_seconds(), expected_days * 86400, delta=5)


if __name__ == "__main__":
    unittest.main()
