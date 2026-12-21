import json
import os
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from musiccraft.local_midi import LocalMidiClient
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
        server = WorkbenchServer(("127.0.0.1", 0), planner, self.store, local_midi=LocalMidiClient(enabled=False))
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

    def test_project_store_concurrent_reads_and_writes(self):
        with TemporaryDirectory() as folder:
            store = ProjectStore(str(Path(folder) / "concurrent.sqlite3"))
            self.addCleanup(store.close)
            proj = store.create("Concurrent")
            score_dict = json.loads(json.dumps(asdict(self.score)))
            plan_dict = json.loads(json.dumps({**asdict(PLAN), "meter": list(PLAN.meter), "tracks": list(PLAN.tracks)}))
            store.save_version(proj.id, "v1", plan_dict, score_dict, self.midi)

            def writer(worker_id: int) -> None:
                for step in range(15):
                    store.save_setting("k", f"{worker_id}:{step}")
                    store.update(proj.id, f"Concurrent-{worker_id}-{step}")

            def reader() -> None:
                for _ in range(30):
                    store.setting("k")
                    store.list()
                    store.get(proj.id)
                    store.detail(proj.id)
                    store.version(proj.id, 1)
                    store.sessions(proj.id)
                    store.session(proj.id, proj.id)
                    store.turns(proj.id, proj.id)
                    store.midi(proj.id, 1)

            with ThreadPoolExecutor(max_workers=6) as pool:
                futures = [pool.submit(writer, i) for i in range(2)] + [pool.submit(reader) for _ in range(4)]
                for future in futures:
                    future.result()

    def test_rhyme_book_batch_check_and_prompt_context(self):
        with TemporaryDirectory() as folder:
            db_path = Path(folder) / "xinyun.sqlite3"
            with sqlite3.connect(db_path) as db:
                db.executescript("""
                    CREATE TABLE source (url TEXT, title TEXT, sha256 TEXT, retrieved_at TEXT, raw_path TEXT);
                    CREATE TABLE departments (id TEXT PRIMARY KEY, name TEXT, finals TEXT);
                    CREATE TABLE entries (char TEXT, rhyme_id TEXT, tone INTEGER, sections TEXT, notes TEXT, PRIMARY KEY (char, rhyme_id, tone));
                    INSERT INTO source VALUES ('https://example.invalid', 'test', 'abc', '2026-01-01', 'raw/x.html');
                    INSERT INTO departments VALUES ('01', '一麻', '["a","ia","ua"]');
                    INSERT INTO entries VALUES ('花', '01', 1, '["阴平"]', '[]');
                    INSERT INTO entries VALUES ('家', '01', 1, '["阴平"]', '[]');
                """)
            book = RhymeBook(db_path)
            self.assertEqual(book.source()["title"], "test")
            checked = book.check("春风吹落花\n明月照人家")
            self.assertEqual(checked["common_rhyme_ids"], ["01"])
            ctx = book.prompt_context("写一首押一麻韵、韵脚为「花」「家」的歌词")
            self.assertIn("花", ctx["character_candidates"])
            self.assertEqual(ctx["explicit_rhyme_examples"]["一麻"], "家花")

    def test_ai_draft_edit_works_on_unsaved_changes_without_committing_version(self):
        url = self.project_url(RemotePlanner("https://example.invalid", "test"))
        project = self.project.id
        plan_v1 = json.loads(json.dumps({**asdict(PLAN), "meter": list(PLAN.meter), "tracks": list(PLAN.tracks)}))
        score_v1 = json.loads(json.dumps(asdict(self.score)))
        self.store.save_version(project, "first", plan_v1, score_v1, self.midi)
        # Simulate another newer version saved in DB while user edits an older/unsaved draft.
        self.store.save_version(project, "second", plan_v1, score_v1, self.midi)

        unsaved_score = json.loads(json.dumps(score_v1))
        unsaved_score["tracks"][0]["notes"].append({
            "id": "piano-unsaved", "pitch": 72, "tick": 0, "duration": 480, "velocity": 90,
        })
        unsaved_plan = {**plan_v1, "tempo": 112}

        payload = {
            "text": "Keep my unsaved note and set tempo to 125",
            "session_id": project,
            "commit": False,
            "draft": {"plan": unsaved_plan, "score": unsaved_score},
            "timeline_range": {"start_tick": 0, "end_tick": 1920},
            "active_track": "piano",
        }
        edit = {
            "type": "edit",
            "summary": "调整速度为 125",
            "operations": [{"type": "update_plan", "changes": {"tempo": 125}}],
        }
        with patch.object(RemotePlanner, "plan", return_value=edit) as plan_mock:
            with urlopen(Request(url + "/messages", data=json.dumps(payload).encode()), timeout=2) as response:
                self.assertEqual(response.status, 200)
                body = json.load(response)
            passed_current = plan_mock.call_args.args[1]
            self.assertEqual(passed_current["plan"]["tempo"], 112)
            self.assertEqual(passed_current["timeline_range"], {"start_tick": 0, "end_tick": 1920})
            self.assertTrue(any(n["id"] == "piano-unsaved" for n in passed_current["score"]["tracks"][0]["notes"]))

        self.assertFalse(body["committed"])
        self.assertEqual(body["type"], "edit")
        self.assertEqual(body["plan"]["tempo"], 125)
        self.assertTrue(any(n["id"] == "piano-unsaved" for n in body["score"]["tracks"][0]["notes"]))
        # Must NOT create a DB version row when commit=False.
        self.assertIsNone(self.store.version(project, 3))
        turns = self.store.turns(project, project)
        self.assertEqual(len(turns), 2)
        self.assertTrue(json.loads(turns[1]["content"])["applied"])

        # Reply/question on unsaved draft also succeeds without version conflict.
        with patch.object(RemotePlanner, "plan", return_value={"type": "reply", "reply": "当前草稿速度为 112 BPM。"}):
            with urlopen(Request(url + "/messages", data=json.dumps(payload).encode()), timeout=2) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(json.load(response)["type"], "reply")

        # Invalid draft is rejected with 422.
        bad_payload = {
            "text": "Edit",
            "session_id": project,
            "commit": False,
            "draft": {"plan": {**unsaved_plan, "tempo": 999}, "score": unsaved_score},
        }
        with self.assertRaises(HTTPError) as err:
            urlopen(Request(url + "/messages", data=json.dumps(bad_payload).encode()), timeout=2)
        self.assertEqual(err.exception.code, 422)

    def test_ai_draft_generate_from_empty_project_without_committing(self):
        url = self.project_url(RemotePlanner("https://example.invalid", "test"))
        project = self.project.id
        gen = {
            "type": "generate",
            "plan": json.loads(json.dumps({**asdict(PLAN), "meter": list(PLAN.meter), "tracks": list(PLAN.tracks)})),
        }
        payload = {"text": "Generate a piano bar", "session_id": project, "commit": False, "draft": None}
        with patch.object(RemotePlanner, "plan", return_value=gen):
            with urlopen(Request(url + "/messages", data=json.dumps(payload).encode()), timeout=2) as response:
                self.assertEqual(response.status, 200)
                body = json.load(response)
        self.assertFalse(body["committed"])
        self.assertEqual(body["type"], "generate")
        self.assertEqual(len(body["score"]["tracks"]), 1)
        self.assertIsNone(self.store.version(project, 1))
