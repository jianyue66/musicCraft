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
from musiccraft.remote_planner import MAX_CONTEXT_LIMIT, ContextLimitExceeded, RemotePlanner, build_messages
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

    def test_http_save_and_history(self):
        server = WorkbenchServer(("127.0.0.1", 0), RemotePlanner.empty(), self.store)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/api/projects/{self.project.id}"
        # Use the JSON shape a browser sends, rather than dataclass tuples.
        data = json.loads(json.dumps({"plan": asdict(PLAN), "score": asdict(self.score)}))
        data["score"]["ppq"] = 0
        with self.assertRaises(HTTPError) as error:
            urlopen(Request(url + "/manual", data=json.dumps(data).encode()), timeout=2)
        self.assertEqual(error.exception.code, 422)
        self.assertIsNone(self.store.version(self.project.id, 1))
        data["score"]["ppq"] = self.score.ppq
        for version in (1, 2):
            with urlopen(Request(url + "/manual", data=json.dumps(data).encode()), timeout=2) as response:
                self.assertEqual(json.load(response), {"project_id": self.project.id, "version": version, "type": "manual"})
        with urlopen(url, timeout=2) as response:
            detail = json.load(response)
        self.assertNotIn("score", detail["versions"][0])
        self.assertEqual(detail["latest_version"]["version_no"], 2)
        with urlopen(url + "/versions/1", timeout=2) as response:
            self.assertEqual(json.load(response)["score"], data["score"])
        with urlopen(url + "/versions/1/midi", timeout=2) as response:
            self.assertEqual(response.read(), self.midi)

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
