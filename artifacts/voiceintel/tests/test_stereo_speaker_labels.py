import os
import struct
import tempfile
import unittest
import wave
from unittest.mock import patch

from flask import render_template

from app.services import audio_service
from app.services.transcription_service import TranscriptionService


class StereoAudioServiceTests(unittest.TestCase):
    def _make_stereo_wav(self, path):
        with wave.open(path, "wb") as output:
            output.setnchannels(2)
            output.setsampwidth(2)
            output.setframerate(16000)
            frames = [
                struct.pack("<hh", 1200, -1200)
                for _ in range(160)
            ]
            output.writeframes(b"".join(frames))

    def test_split_stereo_audio_creates_independent_mono_files(self):
        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, "call.wav")
            self._make_stereo_wav(source)

            paths, error = audio_service.split_stereo_channels(source, directory)

            self.assertIsNone(error)
            self.assertEqual(audio_service.get_audio_channel_count(source), 2)
            self.assertEqual(audio_service.get_audio_channel_count(paths["left"]), 1)
            self.assertEqual(audio_service.get_audio_channel_count(paths["right"]), 1)

    def test_split_stereo_audio_rejects_non_stereo_input(self):
        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, "mono.wav")
            with wave.open(source, "wb") as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(16000)
                output.writeframes(struct.pack("<h", 1000) * 160)

            paths, error = audio_service.split_stereo_channels(source, directory)

            self.assertIsNone(paths)
            self.assertIn("Expected stereo audio", error)

    def test_labels_each_mixed_turn_by_its_louder_stereo_channel(self):
        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, "agent-caller.wav")
            with wave.open(source, "wb") as output:
                output.setnchannels(2)
                output.setsampwidth(2)
                output.setframerate(16000)
                # First second: agent on the left. Second second: caller on
                # the right. A small opposite-channel signal models bleed.
                output.writeframes(
                    b"".join(struct.pack("<hh", 9000, 250) for _ in range(16000))
                    + b"".join(struct.pack("<hh", 250, 9000) for _ in range(16000))
                )

            paths, error = audio_service.split_stereo_channels(source, directory)
            self.assertIsNone(error)
            labeled, label_error = audio_service.label_segments_by_channel(
                paths,
                [
                    {"start": 0.0, "end": 1.0, "text": "Agent greeting"},
                    {"start": 1.0, "end": 2.0, "text": "Caller reply"},
                ],
                agent_channel="left",
            )

            self.assertIsNone(label_error)
            self.assertEqual(
                [segment["speaker"] for segment in labeled],
                ["agent", "caller"],
            )

    def test_turn_containing_both_speakers_rejects_labeled_view(self):
        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, "merged-turn.wav")
            with wave.open(source, "wb") as output:
                output.setnchannels(2)
                output.setsampwidth(2)
                output.setframerate(16000)
                # One Whisper segment (0-2s) that actually contains an
                # agent-then-caller exchange: left speaks the first second,
                # right speaks the second. Labeling it as one role would be
                # confidently wrong, so the whole labeled view must be
                # rejected.
                output.writeframes(
                    b"".join(struct.pack("<hh", 9000, 250) for _ in range(16000))
                    + b"".join(struct.pack("<hh", 250, 9000) for _ in range(16000))
                )

            paths, error = audio_service.split_stereo_channels(source, directory)
            self.assertIsNone(error)
            labeled, label_error = audio_service.label_segments_by_channel(
                paths,
                [{"start": 0.0, "end": 2.0, "text": "Agent greeting Caller reply"}],
                agent_channel="left",
            )

            self.assertEqual(labeled, [])
            self.assertIsNotNone(label_error)

    def test_split_stereo_channels_uses_collision_proof_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, "call.wav")
            self._make_stereo_wav(source)

            first, error_a = audio_service.split_stereo_channels(source, directory)
            second, error_b = audio_service.split_stereo_channels(source, directory)

            self.assertIsNone(error_a)
            self.assertIsNone(error_b)
            # Same input basename twice must never share temp files.
            self.assertNotEqual(first["left"], second["left"])
            self.assertNotEqual(first["right"], second["right"])

    def test_word_timestamps_split_merged_exchange_and_tolerate_overlap(self):
        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, "exchange.wav")
            with wave.open(source, "wb") as output:
                output.setnchannels(2)
                output.setsampwidth(2)
                output.setframerate(16000)
                # 0.0-1.0s: caller (right) asks "Are you there?"
                # 1.0-1.5s: brief overlap (both loud) during "Mm-hmm."
                # 1.5-2.0s: agent (left) clearly says "Yes."
                # 2.0-3.0s: caller (right) says "Great thanks."
                output.writeframes(
                    b"".join(struct.pack("<hh", 200, 9000) for _ in range(16000))
                    + b"".join(struct.pack("<hh", 6000, 5800) for _ in range(8000))
                    + b"".join(struct.pack("<hh", 9000, 200) for _ in range(8000))
                    + b"".join(struct.pack("<hh", 200, 9000) for _ in range(16000))
                )

            paths, error = audio_service.split_stereo_channels(source, directory)
            self.assertIsNone(error)
            labeled, label_error = audio_service.label_segments_by_channel(
                paths,
                [{"start": 0.0, "end": 3.0, "text": "Are you there? Mm-hmm. Yes. Great thanks."}],
                agent_channel="left",
                words=[
                    {"start": 0.0, "end": 0.3, "word": " Are"},
                    {"start": 0.3, "end": 0.6, "word": " you"},
                    {"start": 0.6, "end": 1.0, "word": " there?"},
                    {"start": 1.0, "end": 1.5, "word": " Mm-hmm."},
                    {"start": 1.5, "end": 2.0, "word": " Yes."},
                    {"start": 2.0, "end": 2.5, "word": " Great"},
                    {"start": 2.5, "end": 3.0, "word": " thanks."},
                ],
            )

            self.assertIsNone(label_error)
            self.assertEqual(
                [(t["speaker"], t["text"]) for t in labeled],
                [
                    ("caller", "Are you there? Mm-hmm."),
                    ("agent", "Yes."),
                    ("caller", "Great thanks."),
                ],
            )

    def test_word_timestamps_still_reject_dual_mono_audio(self):
        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, "dual-mono.wav")
            with wave.open(source, "wb") as output:
                output.setnchannels(2)
                output.setsampwidth(2)
                output.setframerate(16000)
                # Identical signal on both channels — unseparated dual mono.
                output.writeframes(
                    b"".join(struct.pack("<hh", 7000, 7000) for _ in range(32000))
                )

            paths, error = audio_service.split_stereo_channels(source, directory)
            self.assertIsNone(error)
            labeled, label_error = audio_service.label_segments_by_channel(
                paths,
                [{"start": 0.0, "end": 2.0, "text": "Hello there"}],
                agent_channel="left",
                words=[
                    {"start": 0.0, "end": 1.0, "word": " Hello"},
                    {"start": 1.0, "end": 2.0, "word": " there"},
                ],
            )

            self.assertEqual(labeled, [])
            self.assertIsNotNone(label_error)
            self.assertIn("not sufficiently separated", label_error)


class StereoSpeakerLabelTests(unittest.TestCase):
    def test_right_agent_channel_assigns_roles_and_orders_turns(self):
        with tempfile.TemporaryDirectory() as directory:
            left = os.path.join(directory, "left.wav")
            right = os.path.join(directory, "right.wav")
            open(left, "wb").close()
            open(right, "wb").close()

            service = TranscriptionService()

            def fake_transcribe(path):
                if path == left:
                    return {
                        "segments": [{"start": 4.0, "end": 5.0, "text": "Caller question"}],
                        "error": None,
                    }
                return {
                    "segments": [{"start": 1.0, "end": 3.0, "text": "Agent greeting"}],
                    "error": None,
                }

            service.transcribe = fake_transcribe
            with patch(
                "app.services.audio_service.split_stereo_channels",
                return_value=({"left": left, "right": right}, None),
            ):
                result = service.transcribe_stereo_channels(
                    "unused.wav",
                    directory,
                    agent_channel="right",
                )

            self.assertIsNone(result["error"])
            self.assertEqual(
                result["speaker_segments"],
                [
                    {
                        "start": 1.0,
                        "end": 3.0,
                        "text": "Agent greeting",
                        "speaker": "agent",
                    },
                    {
                        "start": 4.0,
                        "end": 5.0,
                        "text": "Caller question",
                        "speaker": "caller",
                    },
                ],
            )

    def test_stereo_failure_returns_safe_unlabeled_fallback(self):
        service = TranscriptionService()
        with patch(
            "app.services.audio_service.split_stereo_channels",
            return_value=(None, "Expected stereo audio; found 1 channel(s)."),
        ):
            result = service.transcribe_stereo_channels("mono.wav", "/tmp")

        self.assertEqual(result["speaker_segments"], [])
        self.assertIn("Expected stereo audio", result["error"])

    def test_channel_error_discards_partial_speaker_transcript(self):
        with tempfile.TemporaryDirectory() as directory:
            left = os.path.join(directory, "left.wav")
            right = os.path.join(directory, "right.wav")
            open(left, "wb").close()
            open(right, "wb").close()

            service = TranscriptionService()

            def fake_transcribe(path):
                if path == left:
                    return {
                        "segments": [{"start": 0.0, "end": 1.0, "text": "Agent only"}],
                        "error": None,
                    }
                return {"segments": [], "error": "Channel transcription failed"}

            service.transcribe = fake_transcribe
            with patch(
                "app.services.audio_service.split_stereo_channels",
                return_value=({"left": left, "right": right}, None),
            ):
                result = service.transcribe_stereo_channels("unused.wav", directory)

            self.assertEqual(result["speaker_segments"], [])
            self.assertIn("Channel transcription failed", result["error"])


class SpeakerLabelTemplateTests(unittest.TestCase):
    def test_detail_template_contains_agent_and_caller_labels(self):
        template_path = os.path.join(
            os.path.dirname(__file__),
            "..",
            "app",
            "templates",
            "voicemail_detail.html",
        )
        with open(template_path, encoding="utf-8") as template:
            markup = template.read()

        self.assertIn("Agent & Caller Transcript", markup)
        self.assertIn("'Agent' if is_agent else 'Caller'", markup)


class StereoPipelineAndTemplateTests(unittest.TestCase):
    def test_new_sftp_item_persists_and_renders_speaker_turns(self):
        from app import create_app, db
        from app.models.voicemail import Transcript, Voicemail
        from app.services.pipeline import process_email_items

        class FakeTranscriber:
            def __init__(self, _model_size):
                pass

            def transcribe(self, _path):
                return {
                    "text": "Agent greeting Caller question",
                    "language": "en",
                    "segments": [
                        {"start": 0.0, "end": 2.0, "text": "Agent greeting"},
                        {"start": 2.0, "end": 4.0, "text": "Caller question"},
                    ],
                    "processing_time": 0.1,
                    "error": None,
                }

            def transcribe_stereo_channels(
                self,
                _path,
                _output_dir,
                agent_channel,
                mixed_transcription=None,
            ):
                assert agent_channel == "left"
                assert mixed_transcription["text"] == "Agent greeting Caller question"
                return {
                    "speaker_segments": [
                        {"start": 0.0, "end": 2.0, "text": "Agent greeting", "speaker": "agent"},
                        {"start": 2.0, "end": 4.0, "text": "Caller question", "speaker": "caller"},
                    ],
                    "error": None,
                }

        saved_environment = {
            key: os.environ.get(key)
            for key in ("DATABASE_URL", "STORAGE_DIR", "SFTP_ENABLED", "SEED_FIVE9_TEAMS")
        }
        try:
            with tempfile.TemporaryDirectory() as directory:
                source = os.path.join(directory, "new-stereo-call.wav")
                open(source, "wb").close()
                os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(directory, 'voiceintel.db')}"
                os.environ["STORAGE_DIR"] = os.path.join(directory, "storage")
                os.environ["SFTP_ENABLED"] = "false"
                os.environ["SEED_FIVE9_TEAMS"] = "false"
                app = create_app()

                with app.app_context(), \
                     patch("app.services.transcription_service.TranscriptionService", FakeTranscriber), \
                     patch("app.services.audio_service.convert_audio", return_value=source), \
                     patch("app.services.audio_service.get_audio_duration", return_value=4.0), \
                     patch("app.services.audio_service.get_file_size", return_value=1024), \
                     patch("app.services.trigger_service.run_triggers"), \
                     patch(
                         "app.services.ai_summary_service.generate_and_store",
                         return_value={"status": "success", "duration_ms": 1},
                     ):
                    process_email_items(app, [{
                        "message_id": "sftp-new-stereo-test",
                        "filename": "8162164041Outbound by agent@example.com @ 3_00_00 PM.wav",
                        "saved_path": source,
                        "sender": "8162164041 <five9-sftp@voiceintel.internal>",
                        "recipient": "",
                        "subject": "8162164041 by agent@example.com",
                        "source": "sftp",
                        "agent": "agent@example.com",
                    }])

                    vm = Voicemail.query.filter_by(message_id="sftp-new-stereo-test").one()
                    transcript = Transcript.query.filter_by(voicemail_id=vm.id).one()
                    self.assertEqual(transcript.speaker_segments[0]["speaker"], "agent")
                    self.assertEqual(transcript.speaker_segments[1]["speaker"], "caller")

                    with app.test_request_context("/voicemails/test"):
                        html = render_template(
                            "voicemail_detail.html",
                            vm=vm,
                            all_teams=[],
                            assignable_users=[],
                            q="",
                        )
                    self.assertIn("Agent &amp; Caller Transcript", html)
                    self.assertIn("Agent · agent@example.com", html)
                    self.assertIn("Caller question", html)
        finally:
            for key, value in saved_environment.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


if __name__ == "__main__":
    unittest.main()