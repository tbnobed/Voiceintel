import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch


class AnalyticsInsightRangeTests(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in ("DATABASE_URL", "STORAGE_DIR", "SFTP_ENABLED", "SEED_FIVE9_TEAMS")}
        self._dir = tempfile.TemporaryDirectory()
        os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(self._dir.name, 'v.db')}"
        os.environ["STORAGE_DIR"] = os.path.join(self._dir.name, "storage")
        os.environ["SFTP_ENABLED"] = "false"
        os.environ["SEED_FIVE9_TEAMS"] = "false"
        from app import create_app, db
        from app.models.voicemail import Transcript, Voicemail

        self.app = create_app()
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.db = db
        now = datetime.utcnow()
        rows = [
            ("recent-vm", "email", now - timedelta(days=2), "recent voicemail about prayer"),
            ("sftp-recent", "sftp", now - timedelta(days=3), "recent recording about donation"),
            ("old-vm", "email", now - timedelta(days=60), "old voicemail about shipping"),
        ]
        for mid, source, when, text in rows:
            vm = Voicemail(message_id=mid, filename=f"{mid}.wav", source=source, received_at=when)
            db.session.add(vm)
            db.session.flush()
            db.session.add(Transcript(voicemail_id=vm.id, text=text))
        db.session.commit()

    def tearDown(self):
        self.ctx.pop()
        self._dir.cleanup()
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_prompt_only_contains_the_selected_period_and_source(self):
        from app.services.insights_service import _build_prompt

        prompt, _ = _build_prompt("7d", "all")
        self.assertIn("Total voicemails and call recordings in this period: 2", prompt)
        self.assertIn("Last 7 days", prompt)
        self.assertNotIn("shipping", prompt)
        self.assertNotIn("Last 30 days", prompt)

        prompt, _ = _build_prompt("7d", "sftp")
        self.assertIn("Total call recordings in this period: 1", prompt)
        self.assertNotIn("prayer", prompt)

        prompt, _ = _build_prompt("all", "email")
        self.assertIn("Total voicemails in this period: 2", prompt)

        prompt, msg = _build_prompt("24h", "all")
        self.assertIsNone(prompt)
        self.assertIn("last 24 hours", msg)

    def test_each_filter_gets_and_shows_its_own_insight(self):
        from app.services import insights_service as svc

        def reply(prompt_text):
            response = MagicMock()
            response.choices = [MagicMock(message=MagicMock(content=prompt_text))]
            return response

        client = MagicMock()
        client.chat.completions.create.side_effect = lambda **kw: reply(
            "**Volume & Trends** " + kw["messages"][0]["content"].split("Period: ")[1].split("\n")[0]
        )
        with patch("openai.OpenAI", return_value=client):
            svc.generate_all_insights()

        self.assertIn("Last 7 days", svc.get_latest_insight("7d", "all").text)
        self.assertIn("Last 90 days", svc.get_latest_insight("90d", "sftp").text)
        self.assertEqual(svc.get_latest_insight("24h", "all").status, "empty")

        with self.app.test_client() as client_http:
            from app.models.user import User
            admin = User.query.filter_by(role="admin").first()
            with client_http.session_transaction() as sess:
                sess["_user_id"] = str(admin.id)
                sess["_fresh"] = True
            data = client_http.get("/analytics/insights?range=30d&source=sftp").get_json()
        self.assertEqual(data["status"], "success")
        self.assertIn("Last 30 days", data["text"])
        self.assertNotIn("Last 7 days", data["text"])

if __name__ == "__main__":
    unittest.main()
