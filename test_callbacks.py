import json
from pathlib import Path
from queue import Full
import tempfile
import unittest
from unittest.mock import patch

from callbacks import Bridge
import connector

LIVE = "l" * 40
RECALL = "r" * 40
BOT = "fictional-bot"
BASELINE = {"speaker": "Rory", "transcript": "The launch deadline is December 12. Jules owns the launch.",
            "start_time": 4}


class Callbacks(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(connector, "ROOT", self.root))
        self.enterContext(patch.object(connector, "DATA", self.root / ".local"))
        self.config = self.root / "approvals.json"
        self.write_policy()
        (self.root / "plan.json").write_text(json.dumps([BASELINE]))
        self.bridge = Bridge("atlas", self.config, "review", LIVE, RECALL)
        connector.run(self.bridge.args("sync", meetings=[], live=False))

    def write_policy(self, approved=True, start="2026-12-02T12:00:00Z"):
        self.config.write_text(json.dumps({"project": "atlas", "meetings": {
            "plan": {"approved": True, "file": "plan.json", "started": "2026-12-01T12:00:00Z"},
            "review": {"approved": approved, "bot_id": BOT, "started": start}
        }}))

    def segment(self, **changes):
        body = {"bot_id": BOT, "speakerName": "Fictional reviewer",
                "timestamp": "2026-12-02T12:00:20.250", "transcription_mode": "sentence",
                "transcript": "The launch deadline is December 19. Mira owns the launch."}
        return self.bridge.receive("live", {}, {**body, **changes})

    def recall(self, question="What changed?", bot=BOT):
        return self.bridge.receive("recall", {"X-Bot-ID": bot}, {"question": question})

    def drain(self):
        return self.bridge.drain(self.bridge.queue.get_nowait())

    def test_authentication_and_bot_scope(self):
        self.assertEqual(self.bridge.auth("/live?token=" + LIVE, None), "live")
        self.assertEqual(self.bridge.auth("/recall", "Bearer " + RECALL), "recall")
        for path, auth in (("/live?token=" + RECALL, None),
                           ("/recall", "Bearer " + LIVE), ("/recall", "é"),
                           ("https://example.org/recall", "Bearer " + RECALL)):
            self.assertIsNone(self.bridge.auth(path, auth))
        self.assertEqual(self.segment(bot_id="different-bot")[0], 403)
        self.assertEqual(self.recall(bot="different-bot")[0], 403)

    def test_live_index_cited_recall_and_postcall_reconciliation(self):
        self.assertEqual(self.segment(transcription_mode="raw"), (202, {"queued": False}))
        self.assertEqual(self.segment(end_of_turn=False), (202, {"queued": False}))
        self.assertEqual(self.segment(), (202, {"queued": True}))
        self.assertEqual(self.segment(), (202, {"queued": True}))
        self.assertEqual(self.drain(), {"updated": 1})
        result = self.recall()[1]
        self.assertEqual(result["answer"], "Launch deadline: December 19. Previously December 12. Mira owns the launch.")
        self.assertEqual(result["evidence"][0]["seconds"], 20.25)
        self.assertEqual(result["evidence"][0]["timing"], "provisional emission offset")
        self.assertEqual(self.bridge.receive("recall", {"X-Bot-ID": BOT, "X-Agent-ID": "optional-agent"},
                                            {"question": "What changed?"}), (200, result))
        self.assertEqual(self.recall(), (200, result))
        self.assertEqual(self.segment()[0], 202)
        self.assertEqual(self.drain(), {"updated": 0})
        final = {**BASELINE, "transcript": "The launch deadline is December 21. Kai owns the launch."}
        policy = json.loads(self.config.read_text())
        policy["meetings"]["review"]["transcript_id"] = "completed-job"
        self.config.write_text(json.dumps(policy))
        with patch("connector.fetch", return_value=[{**final, "words": []}]) as fetch:
            self.assertEqual(connector.run(self.bridge.args("sync", meetings=["review"], live=True))["updated"], 1)
            fetch.assert_called_once_with(BOT, transcript_id="completed-job")
            self.assertEqual(connector.run(self.bridge.args("sync", meetings=["review"], live=True))["updated"], 0)
        self.segment()
        self.assertEqual(self.drain(), {"updated": 0})
        result = self.recall()[1]
        self.assertIn("December 21", result["answer"])
        self.assertEqual(result["evidence"][0]["seconds"], 4)
        self.assertNotIn("timing", result["evidence"][0])

    def test_revoked_bot_cannot_read_or_publish_queued_turns(self):
        self.segment()
        self.drain()
        self.segment()
        connector.run(self.bridge.args("forget", meeting="review"))
        with self.assertRaises(PermissionError):
            self.recall()
        with self.assertRaises(connector.Problem):
            self.drain()
        self.assertIn("Jules", connector.run(self.bridge.args("ask", question="owner"))["answer"])

    def test_changed_start_disables_stream(self):
        self.segment()
        self.write_policy(start="2026-12-02T12:00:10Z")
        self.assertEqual(self.segment()[0], 403)
        with self.assertRaises(PermissionError):
            self.recall()
        with self.assertRaises(connector.Problem):
            self.drain()

    def test_bounded_queue_and_token_redaction(self):
        for _ in range(64):
            self.segment(transcript="Sample " + LIVE + " " + RECALL)
        with self.assertRaises(Full):
            self.segment()
        self.drain()
        saved = connector.run(self.bridge.args("search", question="Sample"))["evidence"]
        self.assertEqual(saved[0]["excerpt"], "Sample [redacted] [redacted]")


if __name__ == "__main__":
    unittest.main()
