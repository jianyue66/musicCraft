import json
import os
import threading
import unittest
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from musiccraft.midi import arrange, encode_midi
from musiccraft.planner import MusicPlan
from musiccraft.projects import ConversationChanged, ProjectStore
from musiccraft.remote_planner import MAX_CONTEXT_LIMIT, ContextLimitExceeded, RemotePlanner, _validate_response, build_messages
from musiccraft.rhyme import RhymeBook
from musiccraft.server import WorkbenchServer, _load_planner


PLAN = MusicPlan(90, "C", "major", (4, 4), 1, "pop", ("piano",), ())


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.store = ProjectStore(":memory:")
        self.addCleanup(self.store.close)
        self.project = self.store.create("Test")
        self.score = arrange(PLAN)
        self.midi = encode_midi(PLAN, self.score)

    def test_late_ai_reply_does_not_write_turns_or_versions(self):
        project = self.project.id
        self.store.save_version(project, "first", asdict(PLAN), asdict(self.score), self.midi)
        _, _, revision = self.store.context(project, project, 10)
        self.store.save_version(project, "manual", asdict(PLAN), asdict(self.score), self.midi)
        with self.assertRaises(ConversationChanged):
            self.store.save_version(project, "edit", asdict(PLAN), asdict(self.score), self.midi,
                                    session_id=project, expected=revision)
        with self.assertRaises(ConversationChanged):
            self.store.save_question(project, "edit", "How?", session_id=project, expected=revision)
        self.assertEqual(self.store.turns(project, project), [])
        self.assertIsNone(self.store.version(project, 3))

    def project_url(self, planner):
        server = WorkbenchServer(("127.0.0.1", 0), planner, self.store)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/api/projects/{self.project.id}"

    def test_http_save_and_history(self):
        url = self.project_url(RemotePlanner.empty())
        # Use the JSON shape a browser sends, rather than dataclass tuples.
        data = json.loads(json.dumps({"plan": asdict(PLAN), "score": asdict(self.score)}))
        data["expected_version"] = 0
        data["score"]["ppq"] = 0
        with self.assertRaises(HTTPError) as error:
            urlopen(Request(url + "/manual", data=json.dumps(data).encode()), timeout=2)
        self.assertEqual(error.exception.code, 422)
        self.assertIsNone(self.store.version(self.project.id, 1))
        data["score"]["ppq"] = self.score.ppq
        for version in (1, 2):
            data["expected_version"] = version - 1
            with urlopen(Request(url + "/manual", data=json.dumps(data).encode()), timeout=2) as response:
                self.assertEqual(json.load(response), {"project_id": self.project.id, "version": version, "type": "manual"})
        data["plan"]["tempo"] = 105
        with self.assertRaises(HTTPError) as error:
            urlopen(Request(url + "/manual", data=json.dumps(data).encode()), timeout=2)
        self.assertEqual(error.exception.code, 409)
        with error.exception as response:
            self.assertEqual(json.load(response)["latest_version"], 2)
        self.assertIsNone(self.store.version(self.project.id, 3))
        with urlopen(url, timeout=2) as response:
            detail = json.load(response)
        self.assertNotIn("score", detail["versions"][0])
        self.assertEqual(detail["latest_version"]["version_no"], 2)
        with urlopen(url + "/versions/1", timeout=2) as response:
            self.assertEqual(json.load(response)["score"], data["score"])
        with urlopen(url + "/versions/1/midi", timeout=2) as response:
            self.assertEqual(response.read(), self.midi)
        data["expected_version"] = 2
        with urlopen(Request(url + "/manual", data=json.dumps(data).encode()), timeout=2) as response:
            self.assertEqual(json.load(response)["version"], 3)

    def test_project_title_rejects_invalid_text(self):
        url = self.project_url(RemotePlanner.empty())
        for title in ("bad\nname", "bad\ud800", "x" * 101):
            with self.assertRaises(HTTPError) as error:
                urlopen(Request(url, method="PUT", data=json.dumps({"title": title}).encode()), timeout=2)
            self.assertEqual(error.exception.code, 400)
        self.assertEqual(self.store.get(self.project.id).title, "Test")

    def test_create_project_requires_json_object(self):
        url = self.project_url(RemotePlanner.empty()).rsplit("/", 1)[0]
        with self.assertRaises(HTTPError) as error:
            urlopen(Request(url, method="POST", data=json.dumps(["wrong"]).encode()), timeout=2)
        self.assertEqual(error.exception.code, 400)

    def test_ai_checks_displayed_version_and_saves_to_selected_session(self):
        url = self.project_url(RemotePlanner("https://example.invalid", "test"))
        project = self.project.id
        session = self.store.create_session(project, "Second")
        self.store.save_version(project, "first", asdict(PLAN), asdict(self.score), self.midi)
        payload = {"text": "Change the tempo", "session_id": session.id, "version": 0}
        edit = {"type": "edit", "operations": [{"type": "update_plan", "changes": {"tempo": 105}}]}
        with patch.object(RemotePlanner, "plan", return_value=edit) as plan:
            with self.assertRaises(HTTPError) as error:
                urlopen(Request(url + "/messages", data=json.dumps(payload).encode()), timeout=2)
            self.assertEqual(error.exception.code, 409)
            plan.assert_not_called()
            payload["version"] = 1
            with urlopen(Request(url + "/messages", data=json.dumps(payload).encode()), timeout=2) as response:
                self.assertEqual(json.load(response)["version"], 2)
            plan.assert_called_once()
        self.assertEqual(self.store.version(project, 2)["plan"]["tempo"], 105)
        self.assertEqual(self.store.turns(project, project), [])
        self.assertEqual([turn["role"] for turn in self.store.turns(project, session.id)], ["user", "assistant"])

    def test_remote_model_requires_https_outside_loopback(self):
        config = {"provider": "openai", "model": "test", "api_key": "test"}
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            RemotePlanner.from_config({**config, "base_url": "http://example.invalid/v1"})
        for address in ("https://example.invalid/v1", "http://127.0.0.1:8080/v1", "http://[::1]:8080/v1"):
            self.assertEqual(RemotePlanner.from_config({**config, "base_url": address}).endpoint,
                             address + "/chat/completions")

    def test_seed_melody_stays_within_each_bar(self):
        plan = MusicPlan(90, "C", "major", (4, 4), 2, "pop", ("melody",), ())
        seed = [{"degree": 0, "tick": 0, "duration": 120}, {"degree": 4, "tick": 1919, "duration": 120}]
        response = {"type": "generate", "plan": json.loads(json.dumps(asdict(plan))), "seed_melody": seed}
        _validate_response(response)
        notes = arrange(plan, seed).tracks[0].notes
        self.assertEqual([note.tick for note in notes], [0, 1680, 1920, 3600])
        seed[1]["tick"] = 1920
        with self.assertRaisesRegex(ValueError, "seed melody"):
            _validate_response(response)

    def test_model_question_can_contain_multiple_lines(self):
        response = {"type": "question", "question": "请选择：\n钢琴或吉他？"}
        self.assertEqual(_validate_response(response), response)

    def test_rhyme_check_reuses_endings(self):
        book = RhymeBook(Path("unused.sqlite3"))
        with patch.object(book, "entries", return_value=[{"rhyme_id": "01"}]) as entries:
            result = book.check("春风吹落花，明月照落花")
        entries.assert_called_once_with(char="花")
        self.assertEqual(result["common_rhyme_ids"], ["01"])
        self.assertEqual(len(result["endings"]), 2)

    @patch.dict(os.environ, {"DEEPSEEK_MAX_TOKENS": "2048"})
    def test_deployment_token_limit_stays_in_effect(self):
        with WorkbenchServer(("127.0.0.1", 0), _load_planner(self.store), self.store) as server:
            planner = server.update_planner({"provider": "openai", "base_url": "https://example.invalid",
                                             "model": "test", "api_key": "test", "max_tokens": 8192})
            self.assertEqual(planner.max_tokens, 2048)
        self.assertEqual(_load_planner(self.store).max_tokens, 2048)

    def test_context_hard_limit_explains_alternative(self):
        with self.assertRaisesRegex(ContextLimitExceeded, "手动编辑"):
            build_messages("Change the tempo", {"score": "a" * MAX_CONTEXT_LIMIT}, [], MAX_CONTEXT_LIMIT)

    @unittest.skipUnless(os.name == "posix", "POSIX file permissions")
    def test_database_and_journal_are_private(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "projects.sqlite3"
            path.touch(mode=0o644)
            store = ProjectStore(str(path))
            try:
                store.save_setting("test", "value")
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.with_name(path.name + "-wal").stat().st_mode & 0o777, 0o600)
            finally:
                store.close()
