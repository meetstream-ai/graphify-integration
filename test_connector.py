from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import connector
import indexing
from transcript import Problem, clean, digest, fetch, normalize


class Integration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(connector, "ROOT", self.root))
        self.enterContext(patch.object(connector, "DATA", self.root / ".local"))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.fixtures = self.root / "fixtures"
        self.fixtures.mkdir()
        for f in Path(__file__).parent.joinpath("fixtures").glob("*.json"):
            (self.fixtures / f.name).write_bytes(f.read_bytes())

    def cli(self, *args, fail=False):
        err, out = io.StringIO(), io.StringIO()
        with redirect_stderr(err), redirect_stdout(out):
            code = connector.main(args)
        self.assertEqual(code, 2 if fail else 0, err.getvalue())
        if fail:
            self.assertEqual(out.getvalue(), "")
            return err.getvalue()
        self.assertEqual(err.getvalue(), "")
        return json.loads(out.getvalue())

    def folder(self):
        return connector.current(connector.DATA / "atlas")[0]

    def edit_config(self, key, **changes):
        config = self.fixtures / "atlas.json"
        data = json.loads(config.read_text())
        data["meetings"][key].update(changes)
        config.write_text(json.dumps(data))

    def test_pinned_graphify_import_and_exact_evidence(self):
        self.assertEqual(self.cli("sync", "review", "plan")["updated"], 2)
        graph = json.loads((self.folder() / indexing.GRAPH).read_bytes())
        self.assertEqual(len(list((self.folder() / "docs").glob("*.md"))), 2)
        self.assertEqual((graph["input_tokens"], graph["output_tokens"]), (0, 0))
        self.assertTrue(any(l["relation"] == "references" for l in graph["links"]))
        result = self.cli("ask", "What changed?")
        self.assertEqual(result["answer"], "Launch deadline: December 19. Previously December 12. Mira owns the launch.")
        self.assertEqual([(e["meeting"], e["timestamp"]) for e in result["evidence"]],
                         [("review", "01:14.250"), ("plan", "00:08.250")])
        for item in result["evidence"]:
            name, line = item["location"].split(":L")
            lines = (self.folder() / name).read_text().splitlines()
            self.assertEqual(lines[int(line)+2].strip(), item["excerpt"])
        self.assertIn("Mira", self.cli("ask", "Who owns the launch?")["answer"])
        self.assertIn("accessibility", self.cli("ask", "why")["answer"])
        self.assertEqual(self.cli("ask", "Who owns the launch budget?"), indexing.NO_ANSWER)
        self.assertEqual(self.cli("search", "release checklist")["evidence"][0]["speaker"], "Jules")

    def test_replay_and_changed_source(self):
        self.cli("sync", "review")
        self.cli("sync", "plan")
        before = self.folder()
        self.assertEqual(self.cli("sync")["unchanged"], 2)
        self.assertEqual(before, self.folder())
        file = self.fixtures / "review.json"
        file.write_text(file.read_text().replace("Mira", "Ivy"))
        self.assertEqual(self.cli("sync")["updated"], 1)
        self.assertFalse(before.exists())
        self.assertEqual(self.cli("ask", "owner")["answer"], "Ivy owns the launch.")
        self.assertEqual(self.cli("search", "Mira"), indexing.NO_ANSWER)

    def test_recall_claims_from_individual_sentences_and_uses_exact_offset(self):
        file = self.fixtures / "review.json"
        file.write_text(json.dumps([
            {"start_time": 1300.129, "speaker": "Rowan", "transcript":
             "The launch deadline is now December 21. Kai owns the launch. Please update the board."},
            {"start_time": 1302, "speaker": "Rowan", "transcript":
             "Is the launch deadline December 22? If we need to, Mira owns the launch."},
        ]))
        self.cli("sync")
        answer = self.cli("ask", "What changed?")
        self.assertEqual(answer["answer"],
                         "Launch deadline: December 21. Previously December 12. Kai owns the launch.")
        self.assertEqual(answer["evidence"][0]["source"], "atlas/review#t=1300.129-1")
        self.assertEqual(answer["evidence"][0]["timestamp"], "21:40.129")
        self.assertEqual(self.cli("ask", "owner")["answer"], "Kai owns the launch.")
        self.assertIn("atlas/review#t=1300.129-1", (self.folder() / "docs/review.md").read_text())

    def test_later_unresolved_updates_prevent_stale_answers(self):
        self.cli("sync")
        file = self.fixtures / "review.json"
        rows = json.loads(file.read_text())
        rows.append({"start_time": 92, "speaker": "Rowan", "transcript":
                     "Mira no longer owns the launch. The launch owner is TBD."})
        file.write_text(json.dumps(rows))
        self.cli("sync")
        self.assertEqual(self.cli("ask", "owner"), indexing.NO_ANSWER)
        self.assertEqual(self.cli("ask", "deadline")["answer"],
                         "Launch deadline: December 19. Previously December 12.")
        self.assertEqual(self.cli("ask", "What is the launch deadline and who owns it?"), indexing.NO_ANSWER)
        rows.append({"start_time": 96, "speaker": "Rowan", "transcript":
                     "The launch deadline moved, and we have yet to confirm its replacement."})
        file.write_text(json.dumps(rows))
        self.cli("sync")
        for question in ("deadline", "why", "what changed"):
            self.assertEqual(self.cli("ask", question), indexing.NO_ANSWER)
        self.assertTrue(self.cli("search", "deadline moved")["evidence"])

    def test_later_withdrawals_are_searchable_and_prevent_stale_answers(self):
        file = self.fixtures / "review.json"
        rows = json.loads(file.read_text())
        rows.extend([
            {"start_time": 1303, "speaker": "Rowan", "transcript":
             "We no longer have a launch deadline. We will confirm the new date later."},
            {"start_time": 1304, "speaker": "Rowan", "transcript":
             "Mira does not own the launch anymore. We will confirm the new owner later."},
        ])
        file.write_text(json.dumps(rows))
        self.cli("sync")
        for question in ("deadline", "why", "what changed", "owner"):
            self.assertEqual(self.cli("ask", question), indexing.NO_ANSWER)
        for excerpt, offset in (("no longer have a launch deadline", 1303),
                                ("does not own the launch anymore", 1304)):
            evidence = self.cli("search", excerpt)["evidence"][0]
            self.assertEqual(evidence["seconds"], offset)
            self.assertEqual(evidence["meeting"], "review")

    def test_ordinal_restatement_preserves_prior_reason_and_citations(self):
        config = self.fixtures / "atlas.json"
        approvals = json.loads(config.read_text())
        approvals["meetings"]["qa"] = {
            "approved": True, "file": "qa.json", "started": "2026-12-15T07:00:00Z",
        }
        config.write_text(json.dumps(approvals))
        (self.fixtures / "qa.json").write_text(json.dumps([
            {"start_time": 12.75, "speaker": "Rowan",
             "transcript": "The launch deadline is December 19th. Mira owns the launch."},
        ]))
        self.cli("sync")
        result = self.cli("ask", "What changed?")
        self.assertEqual(result["answer"],
                         "Launch deadline: December 19. Previously December 12. Mira owns the launch.")
        self.assertEqual([e["source"] for e in result["evidence"]],
                         ["atlas/qa#t=12.75-1", "atlas/plan#t=8.25-1"])
        reason = self.cli("ask", "Why did the launch deadline change?")
        self.assertEqual(reason["answer"], "Because accessibility testing needs another week.")
        self.assertEqual([(e["source"], e["timestamp"]) for e in reason["evidence"]],
                         [("atlas/review#t=74.25-1", "01:14.250"),
                          ("atlas/plan#t=8.25-1", "00:08.250")])

    def test_fixture_identity_survives_approval_relocation(self):
        self.cli("sync")
        previous = self.folder()
        moved = self.root / "moved"
        moved.mkdir()
        for name in ("atlas.json", "plan.json", "review.json"):
            (self.fixtures / name).rename(moved / name)
        args = ("--config", str(moved / "atlas.json"))
        self.assertEqual(self.cli(*args, "sync")["unchanged"], 2)
        self.assertEqual(self.cli(*args, "ask", "owner")["answer"], "Mira owns the launch.")
        self.assertEqual(previous, self.folder())

    def test_incomplete_approvals_cannot_remove_a_good_graph(self):
        self.cli("sync")
        previous = self.folder()
        original = self.fixtures / "atlas.json"
        alternate = self.fixtures / "alternate.json"
        data = json.loads(original.read_text())
        del data["meetings"]["review"]
        alternate.write_text(json.dumps(data))
        alternate_args = ("--config", str(alternate))
        for args in (("rebuild",), ("sync", "plan")):
            self.assertIn("Stored meeting missing", self.cli(*alternate_args, *args, fail=True))
        self.edit_config("review", started="2026-12-04T10:00:00Z")
        self.cli("rebuild", fail=True)
        self.assertEqual(previous, self.folder())
        self.assertTrue((previous / indexing.GRAPH).is_file())

    def test_source_aliases_and_duplicate_fields_are_rejected(self):
        self.cli("sync", "plan")
        previous = self.folder()
        original = self.fixtures / "atlas.json"
        config = json.loads(original.read_text())
        config["meetings"]["alias"] = {"approved": True, "file": "plan.json", "started": "2026-12-05T12:00:00Z"}
        original.write_text(json.dumps(config))
        self.assertIn("distinct source", self.cli("sync", "alias", fail=True))
        config["meetings"]["plan"]["approved"] = False
        original.write_text(json.dumps(config))
        self.assertIn("another meeting", self.cli("sync", "alias", fail=True))
        (self.fixtures / "alias.json").hardlink_to(self.fixtures / "plan.json")
        config["meetings"]["alias"]["file"] = "alias.json"
        original.write_text(json.dumps(config))
        self.assertIn("alternate hard links", self.cli("sync", "alias", fail=True))
        original.write_text('{"project":"atlas","meetings":{},"meetings":{}}')
        self.assertIn("unique", self.cli("rebuild", fail=True))
        self.assertEqual(previous, self.folder())

    def test_legacy_generation_is_cited_safely_and_upgraded(self):
        review = self.fixtures / "review.json"
        review.write_text(json.dumps([
            {"start_time": 1300.129, "speaker": "Rowan", "transcript": "Kai owns the launch."},
            {"start_time": 1302, "speaker": "Rowan", "transcript": "Notes [redacted] obsolete remainder."},
        ]))
        render = indexing.render
        with patch("indexing.render", side_effect=lambda *a, **kw: render(*a, legacy=True)):
            self.cli("sync")
        prior = self.folder()
        state_path = prior / "sources.json"
        state = json.loads(state_path.read_text())
        del state["format"]
        for meeting, source in state["sources"].items():
            source["identity"] = digest(f"file/{(self.fixtures / (meeting + '.json')).resolve()}")
        state_path.write_text(json.dumps(state))
        self.assertEqual(self.cli("ask", "owner")["evidence"][0]["source"], "atlas/review#t=1300.129-1")
        self.assertEqual(self.cli("search", "obsolete remainder"), indexing.NO_ANSWER)
        self.assertTrue(self.cli("status")["needs_rebuild"])
        self.cli("rebuild")
        self.assertFalse(prior.exists())
        self.assertFalse(self.cli("status")["needs_rebuild"])
        self.assertNotIn("obsolete remainder", (self.folder() / "sources.json").read_text())

    def test_projects_with_same_meeting_name(self):
        self.cli("sync")
        self.cli("--project", "harbor", "sync")
        self.assertEqual(self.cli("--project", "harbor", "ask", "deadline"), indexing.NO_ANSWER)
        self.assertEqual(self.cli("search", "marina"), indexing.NO_ANSWER)
        self.cli("--config", str(self.fixtures / "harbor.json"), "sync", fail=True)
        self.cli("--project", "Not valid", "sync", fail=True)

    def test_missing_or_invalid_transcript_preserves_last_good_generation(self):
        self.cli("sync", "plan")
        old = self.folder()
        file = self.fixtures / "review.json"
        file.unlink()
        self.cli("sync", fail=True)
        for data in ("[]", "{}", "not-json", '[{"transcript":"missing timestamp"}]'):
            file.write_text(data)
            self.cli("sync", fail=True)
        self.assertEqual(old, self.folder())
        self.assertIn("December 12", self.cli("ask", "deadline")["answer"])

    def test_failed_index_does_not_publish(self):
        self.cli("sync", "plan")
        old = self.folder()
        with patch("indexing.subprocess.run", side_effect=subprocess.TimeoutExpired("private", 60)):
            self.assertNotIn("private", self.cli("sync", fail=True))
        self.assertEqual(self.folder(), old)
        self.assertEqual(list(old.parent.glob("gen-*")), [old])
        self.assertEqual(self.cli("ask", "owner")["answer"], "Jules owns the launch.")

    def test_revocation_survives_failed_rebuild_and_blocks_replay(self):
        self.cli("sync")
        with patch("indexing.version", return_value="unsupported"):
            self.cli("forget", "review", fail=True)
        self.assertEqual(self.cli("search", "Mira"), indexing.NO_ANSWER)
        self.cli("sync", "review", fail=True)
        self.assertEqual(self.cli("rebuild"), {"rebuilt": 1})
        self.assertNotIn("review.md", (self.folder() / indexing.GRAPH).read_text())
        self.cli("forget", "review")
        self.cli("forget", "plan")
        self.assertIsNone(self.cli("status")["graph"])
        self.assertEqual(self.cli("ask", "deadline"), indexing.NO_ANSWER)

    def test_approval_removed_before_rebuild(self):
        self.cli("sync")
        self.edit_config("review", approved=False)
        self.assertEqual(self.cli("search", "Mira"), indexing.NO_ANSWER)
        self.cli("sync", "review", fail=True)
        self.assertEqual(self.cli("rebuild"), {"rebuilt": 1})

    def test_corrupt_graph_is_not_bypassed(self):
        self.cli("sync")
        graph = self.folder() / indexing.GRAPH
        data = json.loads(graph.read_bytes())
        data["links"] = []
        graph.write_text(json.dumps(data))
        self.cli("ask", "deadline", fail=True)
        self.cli("rebuild")
        self.assertIn("Mira", self.cli("ask", "owner")["answer"])

    def test_only_explicit_live_ids_are_fetched(self):
        path = self.fixtures / "atlas.json"
        path.write_text(json.dumps({"project":"atlas", "meetings":{
            "qa":{"approved":True, "started":"2026-01-02T00:00:00Z", "bot_id":"sample-bot"},
            "denied":{"approved":False}
        }}))
        with patch("connector.fetch", return_value=[{"start_time":2,"speaker":"QA","transcript":"test"}]) as get:
            self.cli("sync", "--live", fail=True)
            self.cli("sync", "--liv", "qa", fail=True)
            self.cli("sync", "qa", fail=True)
            self.cli("sync", "--live", "qa", "denied", fail=True)
            get.assert_not_called()
            self.cli("sync", "--live", "qa")
            get.assert_called_once_with("sample-bot")
        self.assertNotIn("sample-bot", (self.folder() / "sources.json").read_text())

    def test_secrets_are_excluded_from_disk_and_graph_process(self):
        key = "fixture-private-sentinel"
        os.environ["MEETSTREAM_API_KEY"] = key
        file = self.fixtures / "plan.json"
        file.write_text(json.dumps([{"start_time":0,"speaker":"abc@example.org",
                                    "transcript":"Note " + key + " https://example.com/test API_KEY=sample999"},
                                    {"start_time":1,"speaker":"Rowan",
                                     "transcript":"Note Password: sample words here."},
                                    {"start_time":2,"speaker":"Rowan",
                                     "transcript":"Note MEETSTREAM_\u200bAPI_KEY=syntheticvalue"},
                                    {"start_time":3,"speaker":"Rowan",
                                     "transcript":"Note refresh-token: another example phrase."}]))
        with patch("indexing.subprocess.run", wraps=subprocess.run) as child:
            self.cli("sync", "plan")
            self.assertNotIn("MEETSTREAM_API_KEY", child.call_args.kwargs["env"])
        data = json.dumps(self.cli("search", "Note")) + "".join(
            p.read_text() for p in self.folder().rglob("*") if p.is_file())
        for secret in (key, "example.org", "example.com", "sample999",
                       "words here", "syntheticvalue", "example phrase"):
            self.assertNotIn(secret, data)
        self.assertIn("[redacted]", data)

    def test_concurrent_cli_imports(self):
        for module in ("connector.py", "indexing.py", "transcript.py"):
            (self.root / module).write_bytes(Path(__file__).with_name(module).read_bytes())
        def sync(meeting):
            return subprocess.run([sys.executable, "-B", "connector.py", "sync", meeting],
                                  cwd=self.root, capture_output=True, timeout=40).returncode
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(sync, ("plan", "review"))), [0, 0])
        self.assertEqual(self.cli("status")["meetings"], 2)


class Contract(unittest.TestCase):
    def test_cancellations_are_scoped_to_the_relevant_claim(self):
        cases = [
            ("The launch deadline was withdrawn.", {"deadline": None, "reason": None}),
            ("We canceled the launch deadline.", {"deadline": None, "reason": None}),
            ("Launch deadline cancelled.", {"deadline": None, "reason": None}),
            ("Mira no longer owns the launch.", {"owner": None}),
            ("Mira doesn't own the launch.", {"owner": None}),
            ("Mira doesn’t own the launch.", {"owner": None}),
            ("Launch owner assignment withdrawn.", {"owner": None}),
            ("The launch is cancelled.", {"deadline": None, "reason": None, "owner": None}),
            ("We cancelled the launch.", {"deadline": None, "reason": None, "owner": None}),
            ("The launch has been withdrawn.", {"deadline": None, "reason": None, "owner": None}),
            ("We cancelled the launch checklist review.", {}),
            ("We cancelled the launch deadline tracker.", {}),
            ("We no longer have a launch deadline estimate.", {}),
            ("Mira does not own the launch budget.", {}),
            ("Mira no longer owns the launch budget.", {}),
            ("Mira doesn't own the launch anymore?", {}),
            ("If testing slips, we no longer have a launch deadline.", {}),
        ]
        for sentence, claim in cases:
            with self.subTest(sentence=sentence):
                self.assertEqual(indexing.claim(sentence), claim)

    def test_invalid_ordinals_and_cancellation_do_not_reuse_old_reason(self):
        self.assertIsNone(indexing.claim("The launch deadline is December 19nd.")["deadline"])
        self.assertIsNone(indexing.claim("The launch deadline is February 30th.")["deadline"])
        evidence = [{"excerpt": excerpt} for excerpt in (
            "The launch deadline is December 12.",
            "The launch deadline is December 19 because accessibility testing needs another week.",
            "We no longer have a launch deadline.",
            "The launch deadline is December 19th.",
        )]
        self.assertEqual(indexing.recall(evidence, "why"), indexing.NO_ANSWER)
        self.assertEqual(indexing.recall(evidence, "deadline")["answer"], "Launch deadline: December 19.")

    def test_bad_timestamps_and_unknown_speakers(self):
        for stamp in (False, -1, float("inf"), float("nan"), None, "1"):
            with self.assertRaises(Problem):
                normalize([{"start_time":stamp, "transcript":"Hello"}])
        self.assertEqual(normalize([{"start_time":0,"transcript":"Hello"}])[0]["speaker"], "Unknown")

    def test_segment_with_word_details_uses_segment_offset(self):
        turns = normalize([{"speaker": "Fictional", "start_time": 21.25, "transcript": "Mira owns the launch.",
                            "words": [{"noise": "provider detail"}]}])
        self.assertEqual(turns, [{"speaker": "Fictional", "seconds": 21.25,
                                  "excerpt": "Mira owns the launch."}])

    @patch.dict(os.environ, {"MEETSTREAM_API_KEY":"dummy-key"})
    @patch("transcript.http.client.HTTPSConnection")
    def test_fetch_selects_exact_transcript_job(self, https):
        client = https.return_value
        response = client.getresponse.return_value
        response.status = 200
        response.read.return_value = b"[]"
        self.assertEqual(fetch("sample", transcript_id="approved-job"), [])
        client.request.assert_called_once_with("GET", "/api/v1/transcript/approved-job/get_transcript",
                                               headers={"Authorization":"Token dummy-key"})
        with self.assertRaises(Problem):
            fetch("sample", transcript_id="")
        self.assertEqual(client.request.call_count, 1)

    @patch.dict(os.environ, {"MEETSTREAM_API_KEY":"dummy-key"})
    @patch("transcript.http.client.HTTPSConnection")
    def test_formatted_get_and_safe_errors(self, https):
        client = https.return_value
        response = client.getresponse.return_value
        response.status = 200
        response.read.return_value = b"[]"
        self.assertEqual(fetch("sample"), [])
        https.assert_called_with("api.meetstream.ai", timeout=12)
        client.request.assert_called_once_with("GET", "/api/v1/bots/sample/get_transcript",
                                               headers={"Authorization":"Token dummy-key"})
        for status, body, expected in [
            (202, b'{"message":"Current status: Skipped"}', "skipped"),
            (202, b'{"transcript_status":"Processing"}', "processing"),
            (302, b"private", "HTTP 302"), (403, b"private", "HTTP 403"),
        ]:
            response.status, response.read.return_value = status, body
            with self.assertRaisesRegex(Problem, expected) as exc:
                fetch("sample")
            self.assertNotIn("private", str(exc.exception))
        client.close.assert_called()


if __name__ == "__main__":
    unittest.main()
