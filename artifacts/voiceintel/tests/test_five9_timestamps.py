import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from app.services.sftp_watcher import _parse_five9_filename


class Five9TimestampTests(unittest.TestCase):
    def _recording(self, directory, date_folder, filename, modified_at):
        recording_dir = os.path.join(directory, "recordings", date_folder)
        os.makedirs(recording_dir, exist_ok=True)
        path = os.path.join(recording_dir, filename)
        with open(path, "wb") as recording:
            recording.write(b"")
        timestamp = modified_at.replace(tzinfo=timezone.utc).timestamp()
        os.utime(path, (timestamp, timestamp))
        return path

    def test_utc_date_folder_does_not_push_late_call_to_tomorrow(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"DISPLAY_TZ": "America/Chicago"}
        ):
            path = self._recording(
                directory,
                "9_2_2026",
                "5551234567Prayer by agent@example.com @ 11_54_00 PM.wav",
                datetime(2026, 9, 2, 5, 0, 0),
            )

            parsed = _parse_five9_filename(path)

            # 11:54 PM CDT on Sep 1 is 04:54 UTC on Sep 2. The Sep 2
            # directory is a UTC rollover hint, not the local call date.
            self.assertEqual(parsed["recorded_at"], datetime(2026, 9, 2, 4, 54, 0))

    def test_normal_same_day_recording_keeps_directory_date(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"DISPLAY_TZ": "America/Chicago"}
        ):
            path = self._recording(
                directory,
                "8_28_2026",
                "5551234567Prayer by agent@example.com @ 7_39_34 PM.wav",
                datetime(2026, 8, 29, 0, 40, 0),
            )

            parsed = _parse_five9_filename(path)

            self.assertEqual(parsed["recorded_at"], datetime(2026, 8, 29, 0, 39, 34))

    def test_missing_date_folder_uses_uploads_local_date(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"DISPLAY_TZ": "America/Chicago"}
        ):
            path = os.path.join(
                directory,
                "5551234567Prayer by agent@example.com @ 8_00_00 PM.wav",
            )
            with open(path, "wb") as recording:
                recording.write(b"")
            modified_at = datetime(2026, 9, 2, 2, 5, 0, tzinfo=timezone.utc)
            timestamp = modified_at.timestamp()
            os.utime(path, (timestamp, timestamp))

            parsed = _parse_five9_filename(path)

            # At 02:05 UTC it is still Sep 1 in Chicago.
            self.assertEqual(parsed["recorded_at"], datetime(2026, 9, 2, 1, 0, 0))

    def test_future_filename_clock_falls_back_to_upload_time(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"DISPLAY_TZ": "America/Chicago"}
        ):
            path = self._recording(
                directory,
                "9_1_2026",
                "5551234567Prayer by agent@example.com @ 11_54_00 PM.wav",
                datetime(2026, 9, 2, 2, 17, 0),
            )

            parsed = _parse_five9_filename(path)

            # The file arrived at 9:17 PM Central. A completed upload cannot
            # have a filename time of 11:54 PM Central.
            self.assertEqual(parsed["recorded_at"], datetime(2026, 9, 2, 2, 17, 0))


if __name__ == "__main__":
    unittest.main()