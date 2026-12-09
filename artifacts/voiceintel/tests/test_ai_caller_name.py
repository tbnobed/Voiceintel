import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from app.services import ai_summary_service as svc


CALL_SEGMENTS = [
    {"speaker": "agent", "text": "Hello, thank you for calling TBN Donor Services. This is John from Trinity Broadcasting Network."},
    {"speaker": "caller", "text": "This is Lucia Contreras."},
    {"speaker": "agent", "text": "Hello, ma'am. How can I help you today?"},
    {"speaker": "caller", "text": "I need to donate."},
]


def _fake_model_reply(name):
    reply = (
        f"CALLER NAME: {name}\n"
        "SUMMARY: The caller wants to donate.\n"
        "INTENT: Make a donation\n"
        "ACTION ITEMS:\n- Process the donation\n"
        "SUGGESTED RESPONSE: Thank you for your gift."
    )
    response = MagicMock()
    response.choices = [MagicMock(message=MagicMock(content=reply))]
    client = MagicMock()
    client.chat.completions.create.return_value = response
    return client


class CallerNameTests(unittest.TestCase):
    def _run(self, name, transcript="", segments=None):
        client = _fake_model_reply(name)
        with patch("openai.OpenAI", return_value=client):
            result = svc.generate_summary(transcript or "text", speaker_segments=segments)
        prompt = client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
        return result, prompt

    def test_call_prompt_labels_agent_and_caller_turns(self):
        result, prompt = self._run("Lucia Contreras", segments=CALL_SEGMENTS)
        self.assertIn("Caller: This is Lucia Contreras.", prompt)
        self.assertIn("Agent: Hello, thank you for calling", prompt)
        self.assertEqual(result["caller_name"], "Lucia Contreras")

    def test_prompt_contains_no_example_name_to_copy(self):
        _result, prompt = self._run("Unknown", transcript="Hi, please call me back.")
        self.assertNotIn("Gorman", prompt)

    def test_invented_surname_is_discarded(self):
        result, _ = self._run("Lucia Gorman", segments=CALL_SEGMENTS)
        self.assertIsNone(result["caller_name"])

    def test_agent_name_is_never_the_caller_name(self):
        result, _ = self._run("John from Trinity Broadcasting Network", segments=CALL_SEGMENTS)
        self.assertIsNone(result["caller_name"])

    def test_model_commentary_is_stripped(self):
        result, _ = self._run(
            "David Gorman (assuming from context)",
            transcript="Hi, this is David Gorman, please call me back.",
        )
        self.assertEqual(result["caller_name"], "David Gorman")

    def test_voicemail_name_must_be_spoken(self):
        result, _ = self._run("Mary Gorman", transcript="Hi, this is Mary, call me back.")
        self.assertIsNone(result["caller_name"])


class ExistingNameCleanupTests(unittest.TestCase):
    def test_boot_cleanup_clears_only_names_the_caller_never_said(self):
        saved = {k: os.environ.get(k) for k in ("DATABASE_URL", "STORAGE_DIR", "SFTP_ENABLED", "SEED_FIVE9_TEAMS")}
        try:
            with tempfile.TemporaryDirectory() as directory:
                os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(directory, 'v.db')}"
                os.environ["STORAGE_DIR"] = os.path.join(directory, "storage")
                os.environ["SFTP_ENABLED"] = "false"
                os.environ["SEED_FIVE9_TEAMS"] = "false"
                from app import create_app, db, _clear_ungrounded_ai_caller_names
                from app.models.voicemail import Insight, Transcript, Voicemail

                app = create_app()
                with app.app_context():
                    rows = [
                        ("a", "Lucia Gorman", CALL_SEGMENTS),
                        ("b", "Lucia Contreras", CALL_SEGMENTS),
                        ("c", "John", CALL_SEGMENTS),
                    ]
                    for key, name, segs in rows:
                        vm = Voicemail(message_id=f"m-{key}", filename=f"{key}.wav")
                        db.session.add(vm)
                        db.session.flush()
                        db.session.add(Transcript(voicemail_id=vm.id, text="x", speaker_segments=segs))
                        db.session.add(Insight(voicemail_id=vm.id, ai_caller_name=name))
                    db.session.commit()

                    _clear_ungrounded_ai_caller_names()

                    names = {
                        vm.message_id: vm.insights.ai_caller_name
                        for vm in Voicemail.query.all()
                    }
                    self.assertEqual(names, {"m-a": None, "m-b": "Lucia Contreras", "m-c": None})
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
