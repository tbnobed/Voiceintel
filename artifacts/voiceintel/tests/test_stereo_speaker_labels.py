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

    def _write_stereo(self, path, left, right):
        import numpy as np
        stereo = np.empty(len(left) * 2, dtype="<i2")
        stereo[0::2] = left
        stereo[1::2] = right
        with wave.open(path, "wb") as output:
            output.setnchannels(2)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(stereo.tobytes())

    def _tone(self, seconds, amplitude, freq=220.0):
        import numpy as np
        t = np.arange(int(16000 * seconds)) / 16000.0
        return (amplitude * np.sin(2 * np.pi * freq * t)).astype("<i2")

    def test_activity_masks_silence_cross_channel_bleed(self):
        import numpy as np
        silence = np.zeros(16000, dtype="<i2")
        agent = self._tone(1.0, 9000)
        caller = self._tone(1.0, 9000, freq=330.0)
        # 0-1s silence, 1-2s agent on left (bleed 8% on right),
        # 2-3s silence, 3-4s caller on right (bleed 8% on left), 4-5s silence.
        left = np.concatenate([silence, agent, silence, (caller * 0.08).astype("<i2"), silence])
        right = np.concatenate([silence, (agent * 0.08).astype("<i2"), silence, caller, silence])
        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, "call.wav")
            self._write_stereo(source, left, right)
            paths, error = audio_service.split_stereo_channels(source, directory)
            self.assertIsNone(error)
            masks, mask_error = audio_service.build_channel_activity_masks(paths)
            self.assertIsNone(mask_error)

            frames_per_second = int(1 / audio_service.FRAME_SECONDS)

            def active(mask, second):
                start = int((second + 0.4) * frames_per_second)
                end = int((second + 0.6) * frames_per_second)
                return bool(mask[start:end].all())

            self.assertTrue(active(masks["left"], 1))     # agent speaking
            self.assertFalse(active(masks["right"], 1))   # agent bleed silenced
            self.assertTrue(active(masks["right"], 3))    # caller speaking
            self.assertFalse(active(masks["left"], 3))    # caller bleed silenced

            compact = os.path.join(directory, "left_speech.wav")
            time_map = audio_service.write_compacted_channel(paths["left"], masks["left"], compact)
            # Only the agent's own stretch (padded) is kept; caller bleed is dropped.
            self.assertEqual(len(time_map), 1)
            self.assertLess(time_map[0]["orig_start"], 1.0)
            self.assertGreater(time_map[0]["orig_end"], 2.0)
            self.assertLess(time_map[0]["orig_end"], 3.0)

    def test_activity_masks_keep_both_channels_during_true_overlap(self):
        import numpy as np
        agent = self._tone(2.0, 9000)
        caller = self._tone(2.0, 8000, freq=330.0)
        silence = np.zeros(16000, dtype="<i2")
        left = np.concatenate([agent, agent[:16000], silence, (caller * 0.05).astype("<i2")])
        right = np.concatenate([(agent * 0.05).astype("<i2"), caller[:16000], silence, caller])
        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, "overlap.wav")
            self._write_stereo(source, left, right)
            paths, _ = audio_service.split_stereo_channels(source, directory)
            masks, mask_error = audio_service.build_channel_activity_masks(paths)
            self.assertIsNone(mask_error)
            overlap = slice(int(2.3 / audio_service.FRAME_SECONDS), int(2.7 / audio_service.FRAME_SECONDS))
            self.assertTrue(masks["left"][overlap].all())
            self.assertTrue(masks["right"][overlap].all())

    def test_activity_masks_reject_dual_mono_audio(self):
        tone = self._tone(3.0, 7000)
        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, "dual-mono.wav")
            self._write_stereo(source, tone, tone)
            paths, _ = audio_service.split_stereo_channels(source, directory)
            masks, mask_error = audio_service.build_channel_activity_masks(paths)
            self.assertIsNone(masks)
            self.assertIn("not separated", mask_error)


class SpeakerTurnBuilderTests(unittest.TestCase):
    def test_compacted_word_times_map_back_to_original_recording(self):
        time_map = [
            {"orig_start": 2.0, "orig_end": 4.0, "compact_start": 0.0},
            {"orig_start": 20.0, "orig_end": 21.0, "compact_start": 3.0},  # after a 1 s gap
        ]
        restored = audio_service.restore_word_times([
            {"start": 0.5, "end": 0.9, "word": " Hello"},
            {"start": 3.1, "end": 3.4, "word": " Can"},
            {"start": 2.6, "end": 3.05, "word": " you"},  # mostly inside the gap
        ], time_map)
        self.assertEqual([(w["start"], w["end"]) for w in restored[:2]], [(2.5, 2.9), (20.1, 20.4)])
        self.assertGreaterEqual(restored[2]["start"], 20.0)

    def test_sentences_stay_whole_and_backchannel_follows(self):
        from app.services.transcription_service import build_speaker_turns

        turns = build_speaker_turns({
            "agent": [
                {"start": 0.0, "end": 0.4, "word": " How"},
                {"start": 0.4, "end": 0.8, "word": " are"},
                {"start": 0.8, "end": 1.2, "word": " you?"},
                {"start": 3.0, "end": 3.3, "word": " Mm-hmm."},
                {"start": 6.0, "end": 6.4, "word": " Okay."},
            ],
            "caller": [
                {"start": 1.5, "end": 1.9, "word": " I've"},
                {"start": 1.9, "end": 2.3, "word": " been"},
                {"start": 2.3, "end": 2.9, "word": " splitting"},
                {"start": 2.95, "end": 3.6, "word": " wood"},
                {"start": 3.6, "end": 4.2, "word": " today."},
                {"start": 4.4, "end": 4.8, "word": " It"},
                {"start": 4.8, "end": 5.4, "word": " hurts."},
            ],
        })

        self.assertEqual(
            [(t["speaker"], t["text"]) for t in turns],
            [
                ("agent", "How are you?"),
                # The backchannel starts mid-sentence but the sentence stays whole.
                ("caller", "I've been splitting wood today."),
                ("agent", "Mm-hmm."),
                ("caller", "It hurts."),
                ("agent", "Okay."),
            ],
        )


class StereoSpeakerLabelTests(unittest.TestCase):
    def _patch_masks(self, left, right):
        import numpy as np
        return patch(
            "app.services.audio_service.build_channel_activity_masks",
            return_value=({
                "left": np.ones(10, dtype=bool),
                "right": np.ones(10, dtype=bool),
                "rate": 16000,
                "frame_len": 320,
            }, None),
        )

    def test_right_agent_channel_assigns_roles_and_orders_turns(self):
        with tempfile.TemporaryDirectory() as directory:
            left = os.path.join(directory, "left.wav")
            right = os.path.join(directory, "right.wav")
            for path in (left, right):
                with wave.open(path, "wb") as output:
                    output.setnchannels(1)
                    output.setsampwidth(2)
                    output.setframerate(16000)
                    output.writeframes(struct.pack("<h", 1000) * 3200)

            service = TranscriptionService()
            calls = []

            def fake_transcribe(path, word_timestamps=False, vad_filter=True, drop_unlikely_speech=False):
                calls.append((path, word_timestamps and not vad_filter))
                if path.startswith(left[:-4]):
                    return {"words": [
                        {"start": 4.0, "end": 4.5, "word": " Caller"},
                        {"start": 4.5, "end": 5.0, "word": " question?"},
                    ], "error": None}
                return {"words": [
                    {"start": 1.0, "end": 2.0, "word": " Agent"},
                    {"start": 2.0, "end": 3.0, "word": " greeting."},
                ], "error": None}

            service.transcribe = fake_transcribe
            with patch(
                "app.services.audio_service.split_stereo_channels",
                return_value=({"left": left, "right": right}, None),
            ), self._patch_masks(left, right):
                result = service.transcribe_stereo_channels(
                    "unused.wav",
                    directory,
                    agent_channel="right",
                )

            self.assertIsNone(result["error"])
            self.assertTrue(all(flag for _path, flag in calls))
            self.assertTrue(all(path.endswith("_speech.wav") for path, _flag in calls))
            self.assertEqual(
                [(s["speaker"], s["text"]) for s in result["speaker_segments"]],
                [("agent", "Agent greeting."), ("caller", "Caller question?")],
            )
            # Temporary channel and gated files are cleaned up.
            self.assertFalse(any(name.endswith(".wav") for name in os.listdir(directory)))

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
            for path in (left, right):
                with wave.open(path, "wb") as output:
                    output.setnchannels(1)
                    output.setsampwidth(2)
                    output.setframerate(16000)
                    output.writeframes(struct.pack("<h", 1000) * 3200)

            service = TranscriptionService()

            def fake_transcribe(path, word_timestamps=False, vad_filter=True, drop_unlikely_speech=False):
                if path.startswith(left[:-4]):
                    return {"words": [{"start": 0.0, "end": 1.0, "word": " Agent only"}], "error": None}
                return {"words": [], "error": "Channel transcription failed"}

            service.transcribe = fake_transcribe
            with patch(
                "app.services.audio_service.split_stereo_channels",
                return_value=({"left": left, "right": right}, None),
            ), self._patch_masks(left, right):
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