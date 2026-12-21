"""End-to-end and unit tests for the lyrics -> vocal melody -> vocal-conditioned arrangement workflow."""

from __future__ import annotations

import copy
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from musiccraft.editing import apply_edits, validate_plan, validate_score
from musiccraft.local_midi import LocalMidiClient
from musiccraft.lyrics import analyze_lyrics_draft, assist_lyrics_draft
from musiccraft.midi import PPQ
from musiccraft.projects import ProjectStore, default_lyrics_draft
from musiccraft.remote_planner import RemotePlanner, build_messages
from musiccraft.rhyme import RhymeBook, data_dir
from musiccraft.server import WorkbenchServer, _build_assistant_context
from musiccraft.vocal_arrange import (
    arrange_from_vocal,
    infer_vocal_chords,
    plan_arrangement_from_prompt,
    polish_accompaniment_for_vocal,
)
from musiccraft.vocal_compose import compose_vocal_from_lyrics, recompose_vocal_phrase


SAMPLE_LYRICS = """[主歌]
夜风吹过旧街口
路灯把影子拉长

[副歌]
如果时间能倒流 -
我想再牵你的手"""


class _StubPlanner:
    def __init__(self, *, json_reply: dict | None = None, plan_reply: dict | None = None, api_key: str = "sk-test", fail: Exception | None = None):
        self.api_key = api_key
        self.endpoint = "https://api.example.com/v1/chat/completions"
        self.context_limit = 64000
        self._json_reply = json_reply
        self._plan_reply = plan_reply
        self._fail = fail
        self.chat_calls: list[list[dict]] = []
        self.plan_calls: list[dict] = []

    def chat_json(self, messages: list[dict]) -> dict:
        self.chat_calls.append(messages)
        if self._fail is not None:
            raise self._fail
        return copy.deepcopy(self._json_reply or {})

    def plan(self, text, current=None, history=None, *, local_midi_info=None, assistant_context=None):
        self.plan_calls.append({
            "text": text,
            "current": current,
            "history": history,
            "local_midi_info": local_midi_info,
            "assistant_context": assistant_context,
        })
        return copy.deepcopy(self._plan_reply or {"type": "reply", "reply": "ok"})


class LyricsDraftPersistenceTests(unittest.TestCase):
    def test_fresh_store_and_legacy_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.sqlite3"
            conn = sqlite3.connect(db_path)
            conn.executescript("""
                CREATE TABLE projects (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                INSERT INTO projects VALUES ('p-legacy', '老项目', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
            """)
            conn.commit()
            conn.close()

            store = ProjectStore(str(db_path))
            try:
                legacy = store.get("p-legacy")
                self.assertIsNotNone(legacy)
                self.assertEqual(legacy.title, "老项目")
                self.assertEqual(len(store.list()), 1)
                detail = store.detail("p-legacy")
                self.assertEqual(detail["lyrics_draft"], default_lyrics_draft())
                self.assertEqual(detail["project"]["lyrics_draft"], default_lyrics_draft())

                created = store.create("新词稿项目", lyrics_draft={"raw_text": SAMPLE_LYRICS, "theme": "重逢"})
                loaded = store.get_lyrics_draft(created.id)
                self.assertEqual(loaded["raw_text"], SAMPLE_LYRICS)
                self.assertEqual(loaded["theme"], "重逢")

                updated = store.update_lyrics_draft(created.id, {"raw_text": "新歌词第一句", "style_hint": "ancient"})
                self.assertEqual(updated["raw_text"], "新歌词第一句")
                self.assertEqual(updated["style_hint"], "ancient")
                self.assertTrue(updated["updated_at"])
            finally:
                store.close()

    def test_http_lyrics_draft_crud_and_assist_zero_tracks(self):
        store = ProjectStore(":memory:")
        self.addCleanup(store.close)
        planner = _StubPlanner(json_reply={"raw_text": "[主歌]\n微风吹过山岗\n\n[副歌]\n唱出心中梦想", "summary": "生成两段词稿"})
        server = WorkbenchServer(("127.0.0.1", 0), planner, store, local_midi=LocalMidiClient(enabled=False))
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"

        with urlopen(Request(f"{base}/api/projects", data=json.dumps({"title": "纯词项目", "lyrics_draft": {"raw_text": SAMPLE_LYRICS}}).encode()), timeout=3) as resp:
            self.assertEqual(resp.status, 201)
            proj_id = json.load(resp)["project"]["id"]

        with urlopen(f"{base}/api/projects/{proj_id}/lyrics-draft", timeout=3) as resp:
            data = json.load(resp)
            self.assertEqual(data["lyrics_draft"]["raw_text"], SAMPLE_LYRICS)
            self.assertEqual(data["analysis"]["total_lines"], 4)
            self.assertEqual(len(data["analysis"]["sections"]), 2)

        with urlopen(Request(f"{base}/api/projects/{proj_id}/lyrics-draft", method="PUT", data=json.dumps({"raw_text": "春风吹绿江南岸\n明月照亮旧窗台"}).encode()), timeout=3) as resp:
            data = json.load(resp)
            self.assertEqual(data["analysis"]["total_lines"], 2)

        for action in ("generate", "continue", "polish"):
            with urlopen(Request(f"{base}/api/projects/{proj_id}/lyrics-draft/assist", data=json.dumps({"action": action, "raw_text": "春风吹绿江南岸", "theme": "春天"}).encode()), timeout=3) as resp:
                assisted = json.load(resp)
                self.assertIn("[副歌]", assisted["raw_text"])
                self.assertGreaterEqual(assisted["analysis"]["total_lines"], 2)

        with self.assertRaises(HTTPError) as err:
            urlopen(Request(f"{base}/api/projects/{proj_id}/lyrics-draft", method="PUT", data=json.dumps({"raw_text": "a" * 4001}).encode()), timeout=3)
        self.assertEqual(err.exception.code, 400)

        with self.assertRaises(HTTPError) as err:
            urlopen(f"{base}/api/projects/no-such-id/lyrics-draft", timeout=3)
        self.assertEqual(err.exception.code, 404)

    def test_analyze_lyrics_draft_with_rhyme_book(self):
        book_path = data_dir() / "xinyun.sqlite3"
        book = RhymeBook(book_path) if book_path.is_file() else None
        res = analyze_lyrics_draft(SAMPLE_LYRICS, rhyme_book=book)
        self.assertEqual(res["sections"][0]["section_type"], "verse")
        self.assertEqual(res["sections"][1]["section_type"], "chorus")
        self.assertEqual(res["total_lines"], 4)
        self.assertGreater(res["total_chars"], 20)
        if book is not None:
            self.assertIsNotNone(res["lines"][0]["rhyme_info"])


class LyricsToVocalTests(unittest.TestCase):
    def _assert_valid_vocal_track(self, plan: dict, score: dict, expected_tokens: int, bar_ticks: int):
        validate_plan(plan, editable=True)
        validate_score(plan, score)
        vocal_tracks = [t for t in score["tracks"] if (t.get("instrument") or t.get("role")) == "vocal"]
        self.assertEqual(len(vocal_tracks), 1)
        track = vocal_tracks[0]
        self.assertEqual(track["instrument"], "vocal")
        notes = track["notes"]
        self.assertEqual(len(notes), expected_tokens)
        eighth = PPQ // 2
        for i, note in enumerate(notes):
            self.assertGreaterEqual(note["duration"], eighth)
            self.assertLessEqual(note["duration"], bar_ticks)
            self.assertTrue((note.get("vocal") or {}).get("lyric"))
            if i > 0:
                prev = notes[i - 1]
                self.assertGreater(note["tick"], prev["tick"])
                self.assertGreaterEqual(note["tick"], prev["tick"] + prev["duration"])
        return track

    def test_compose_local_4_4_and_3_4_and_chorus_lift(self):
        res_44 = compose_vocal_from_lyrics(
            SAMPLE_LYRICS,
            compose_mode="local",
            tempo=92,
            key="C",
            scale_mode="major",
            meter=[4, 4],
            vocal_range="female",
            feel="lyrical",
        )
        self.assertEqual(res_44["mode"], "local")
        track_44 = self._assert_valid_vocal_track(res_44["plan"], res_44["score"], expected_tokens=29, bar_ticks=1920)
        # Verse (first 14 notes) should sit lower on average than chorus (last 15 notes, incl. sustain '-')
        verse_avg = sum(n["pitch"] for n in track_44["notes"][:14]) / 14
        chorus_avg = sum(n["pitch"] for n in track_44["notes"][14:]) / 15
        self.assertGreater(chorus_avg, verse_avg)

        res_34 = compose_vocal_from_lyrics(
            "[主歌]\n雪花落满窗\n晚钟声悠长",
            compose_mode="local",
            meter=[3, 4],
            vocal_range="male",
            feel="narrative",
        )
        self._assert_valid_vocal_track(res_34["plan"], res_34["score"], expected_tokens=10, bar_ticks=1440)

    def test_compose_ai_preferred_and_fallback(self):
        ai_notes_p1 = [{"pitch": 60 + i, "tick": i * 240, "duration": 240, "velocity": 88} for i in range(7)]
        ai_notes_p2 = [{"pitch": 62 + i, "tick": 3840 + i * 240, "duration": 240, "velocity": 88} for i in range(7)]
        stub = _StubPlanner(json_reply={"phrases": [
            {"id": "phrase-1", "notes": ai_notes_p1},
            {"id": "phrase-2", "notes": ai_notes_p2},
        ]})
        res_ai = compose_vocal_from_lyrics("[主歌]\n夜风吹过旧街口\n路灯把影子拉长", planner=stub, compose_mode="ai")
        self.assertEqual(res_ai["mode"], "ai")
        self.assertEqual(len(stub.chat_calls), 1)
        track = self._assert_valid_vocal_track(res_ai["plan"], res_ai["score"], expected_tokens=14, bar_ticks=1920)
        self.assertEqual(track["notes"][0]["pitch"], 60)

        # Unconfigured planner triggers automatic local fallback
        res_fb = compose_vocal_from_lyrics("[主歌]\n夜风吹过旧街口", planner=RemotePlanner.empty(), compose_mode="ai")
        self.assertEqual(res_fb["mode"], "local_fallback")
        self.assertTrue(res_fb["fallback_reason"])
        self._assert_valid_vocal_track(res_fb["plan"], res_fb["score"], expected_tokens=7, bar_ticks=1920)

    def test_recompose_single_phrase_isolates_other_phrases(self):
        lyrics = "[主歌]\n第一句歌词来唱\n\n[主歌 2]\n第二句准备重谱\n\n[副歌]\n第三句保持不变"
        composed = compose_vocal_from_lyrics(lyrics, compose_mode="local", feel="narrative", meter=[4, 4])
        plan, score = composed["plan"], composed["score"]
        role = composed["track_role"]
        notes_before = score["tracks"][0]["notes"]
        # 7 chars per phrase -> 21 total
        p1_before = copy.deepcopy(notes_before[:7])
        p2_before = copy.deepcopy(notes_before[7:14])
        p3_before = copy.deepcopy(notes_before[14:])

        recomposed = recompose_vocal_phrase(
            plan,
            score,
            track_role=role,
            phrase_index=1,
            compose_mode="local",
            variant_seed=3,
        )
        notes_after = recomposed["score"]["tracks"][0]["notes"]
        self.assertEqual(notes_after[:7], p1_before)
        self.assertEqual(notes_after[14:], p3_before)
        p2_after = notes_after[7:14]
        self.assertEqual([n["vocal"]["lyric"] for n in p2_after], [n["vocal"]["lyric"] for n in p2_before])
        for note in p2_after:
            self.assertGreaterEqual(note["duration"], PPQ // 2)
            self.assertLessEqual(note["duration"], 1920)


class VocalConditionedArrangementTests(unittest.TestCase):
    def _sample_vocal_project(self):
        lyrics = "[主歌]\n夜风吹过旧街口\n路灯把影子拉长\n\n[副歌]\n如果时间能倒流\n我想再牵你的手"
        res = compose_vocal_from_lyrics(lyrics, compose_mode="local", meter=[4, 4], key="C", scale_mode="major")
        return res["plan"], res["score"], res["track_role"]

    def test_build_compose_tracks_condition_on_vocal_flag(self):
        client = LocalMidiClient(enabled=True)
        _, score, vocal_role = self._sample_vocal_project()
        score["tracks"].append({"role": "piano", "name": "钢琴", "notes": [], "instrument": None, "muted": False})
        score["tracks"].append({"role": "track-9", "name": "静音和声", "notes": copy.deepcopy(score["tracks"][0]["notes"]), "instrument": "vocal", "muted": True})

        default_payload = client._build_compose_tracks(score, ["piano"])
        by_role_def = {t["role"]: t for t in default_payload}
        self.assertTrue(by_role_def[vocal_role]["ignore"])
        self.assertTrue(by_role_def["track-9"]["ignore"])

        cond_payload = client._build_compose_tracks(score, ["piano"], condition_on_vocal=True)
        by_role_cond = {t["role"]: t for t in cond_payload}
        self.assertFalse(by_role_cond[vocal_role]["ignore"])
        self.assertFalse(by_role_cond[vocal_role]["target"])
        self.assertTrue(by_role_cond[vocal_role]["is_vocal"])
        self.assertEqual(by_role_cond[vocal_role]["program"], 73)
        self.assertGreater(len(by_role_cond[vocal_role]["notes"]), 0)
        # Muted vocal track stays ignored even when conditioning on vocal
        self.assertTrue(by_role_cond["track-9"]["ignore"])

    def test_harmony_inference_adapts_to_melody(self):
        plan = {"key": "C", "mode": "major", "meter": [4, 4], "bars": 4, "style": "pop"}
        # Bar 1: C-E-G (C), Bar 2: F-A-C (F), Bar 3: G-B-D (G), Bar 4: A-C-E (Am)
        vocal_notes = [
            {"pitch": 60, "tick": 0, "duration": 480}, {"pitch": 64, "tick": 480, "duration": 480}, {"pitch": 67, "tick": 960, "duration": 960},
            {"pitch": 65, "tick": 1920, "duration": 480}, {"pitch": 69, "tick": 2400, "duration": 480}, {"pitch": 72, "tick": 2880, "duration": 960},
            {"pitch": 67, "tick": 3840, "duration": 480}, {"pitch": 71, "tick": 4320, "duration": 480}, {"pitch": 74, "tick": 4800, "duration": 960},
            {"pitch": 69, "tick": 5760, "duration": 480}, {"pitch": 72, "tick": 6240, "duration": 480}, {"pitch": 76, "tick": 6720, "duration": 960},
        ]
        chords = infer_vocal_chords(plan, vocal_notes, ppq=PPQ)
        symbols = [c["symbol"] for c in chords["chords"]]
        self.assertEqual(symbols, ["C", "F", "G", "Am"])

    def test_arrange_from_vocal_prompt_ai_local_and_vocal_immutability(self):
        plan, score, vocal_role = self._sample_vocal_project()
        original_vocal = copy.deepcopy(score["tracks"][0])

        # Local keyword fallback
        local_plan = plan_arrangement_from_prompt("淡雅的古风编曲，古筝与长笛", plan=plan, vocal_notes=original_vocal["notes"])
        self.assertEqual(local_plan["planner_mode"], "local")
        self.assertIn("guzheng", local_plan["tracks"])
        self.assertIn("flute", local_plan["tracks"])

        # Mocked remote AI arrangement plan
        ai_planner = _StubPlanner(json_reply={
            "style": "rock",
            "tracks": ["overdrive_guitar", "bass", "drums"],
            "density": "high",
            "explanation": "按摇滚乐队要求安排电吉他、贝斯与鼓组。",
        })
        result = arrange_from_vocal(
            plan,
            score,
            prompt="90年代港风流行摇滚，电吉他、贝斯和鼓组",
            vocal_track_role=vocal_role,
            planner=ai_planner,
            composer=None,
        )
        self.assertEqual(result["planner_mode"], "ai")
        self.assertEqual(result["style"], "rock")
        self.assertEqual(len(result["chords"]), result["plan"]["bars"])
        after_vocal = next(t for t in result["score"]["tracks"] if t["role"] == vocal_role)
        self.assertEqual(after_vocal, original_vocal)
        self.assertGreater(len(result["score"]["tracks"]), 1)
        # Accompaniment tracks get balanced vocal-first volume (< 100)
        for trk in result["score"]["tracks"]:
            if trk["role"] != vocal_role:
                self.assertLess(trk.get("volume", 100), 100)

    def test_polish_accompaniment_caps_parallel_notes_and_carves_vocal_space(self):
        # Vocal sings bar 1 (ticks 0..1920 at C5=72), rests in bar 2 (ticks 1920..3840)
        vocal_notes = [
            {"id": "v-1", "pitch": 72, "tick": 0, "duration": 960, "velocity": 92, "vocal": {"lyric": "春", "pinyin": "chun"}},
            {"id": "v-2", "pitch": 74, "tick": 960, "duration": 960, "velocity": 92, "vocal": {"lyric": "风", "pinyin": "feng"}},
        ]
        # Intentionally noisy accompaniment: 12 simultaneous notes at tick 0 right on top of vocal + flute competing
        noisy_score = {
            "ppq": PPQ,
            "length_ticks": 3840,
            "tracks": [
                {"role": "track-1", "name": "主唱", "instrument": "vocal", "muted": False, "notes": vocal_notes},
                {"role": "bass", "name": "贝斯", "instrument": None, "muted": False, "notes": [
                    {"id": "b-1", "pitch": 36, "tick": 0, "duration": 960, "velocity": 110},
                    {"id": "b-2", "pitch": 43, "tick": 0, "duration": 960, "velocity": 105},
                    {"id": "b-3", "pitch": 48, "tick": 0, "duration": 960, "velocity": 100},
                ]},
                {"role": "piano", "name": "钢琴", "instrument": None, "muted": False, "notes": [
                    {"id": "p-1", "pitch": 60, "tick": 0, "duration": 960, "velocity": 105},
                    {"id": "p-2", "pitch": 64, "tick": 0, "duration": 960, "velocity": 105},
                    {"id": "p-3", "pitch": 72, "tick": 0, "duration": 960, "velocity": 105},
                    {"id": "p-4", "pitch": 76, "tick": 0, "duration": 960, "velocity": 105},
                    {"id": "p-5", "pitch": 79, "tick": 0, "duration": 960, "velocity": 105},
                ]},
                {"role": "pad", "name": "Pad", "instrument": None, "muted": False, "notes": [
                    {"id": "pad-1", "pitch": 72, "tick": 0, "duration": 1920, "velocity": 100},
                    {"id": "pad-2", "pitch": 76, "tick": 0, "duration": 1920, "velocity": 100},
                    {"id": "pad-3", "pitch": 79, "tick": 0, "duration": 1920, "velocity": 100},
                ]},
                {"role": "flute", "name": "长笛", "instrument": None, "muted": False, "notes": [
                    {"id": "f-1", "pitch": 74, "tick": 0, "duration": 960, "velocity": 100},
                    {"id": "f-2", "pitch": 76, "tick": 1920, "duration": 960, "velocity": 80},
                ]},
            ],
        }
        polished = polish_accompaniment_for_vocal(
            noisy_score,
            ["bass", "piano", "pad", "flute"],
            vocal_notes,
            ppq=PPQ,
        )
        by_role = {t["role"]: t["notes"] for t in polished["tracks"]}
        # Bass strictly monophonic
        self.assertEqual(len(by_role["bass"]), 1)
        # Pad is NOT starved to empty by bass + piano
        self.assertGreater(len(by_role["pad"]), 0)
        # Flute yields during active vocal bar 1, keeps fill in vocal rest bar 2
        self.assertEqual([n["tick"] for n in by_role["flute"]], [1920])
        # Total simultaneous pitched accompaniment notes at tick 0 (vocal active) <= 4
        simultaneous_at_0 = [
            n
            for role in ("bass", "piano", "pad", "flute")
            for n in by_role[role]
            if n["tick"] <= 0 < n["tick"] + n["duration"]
        ]
        self.assertLessEqual(len(simultaneous_at_0), 4)
        # Every harmony note at tick 0 is ducked in velocity and carved below vocal (72)
        for n in by_role["piano"] + by_role["pad"]:
            if n["tick"] == 0:
                self.assertLess(n["pitch"], 72)
                self.assertLessEqual(n["velocity"], 64)

    def test_arrange_from_vocal_never_leaves_empty_tracks_with_continuous_vocal_or_partial_midigpt(self):
        from musiccraft.composer import ScoreComposer

        # Vocal sings continuously across every beat of every bar (zero rest bars)
        continuous_notes = [
            {
                "id": f"v-{bar * 4 + beat + 1}",
                "pitch": 67 + (beat % 3),
                "tick": bar * 1920 + beat * 480,
                "duration": 460,
                "velocity": 90,
                "vocal": {"lyric": "la", "pinyin": "la"},
            }
            for bar in range(4)
            for beat in range(4)
        ]
        plan = {
            "tempo": 92,
            "key": "C",
            "mode": "major",
            "meter": [4, 4],
            "bars": 4,
            "style": "pop",
            "tracks": ["track-1"],
            "warnings": [],
        }
        score = {
            "ppq": PPQ,
            "length_ticks": 4 * 1920,
            "tracks": [{"role": "track-1", "name": "人声", "instrument": "vocal", "muted": False, "notes": continuous_notes}],
        }

        # 1. Offline multi-track fallback with lead + low_bowed + pad + arpeggio + bass + drums
        ensembles = [
            ["steel_guitar", "bass", "piano"],
            ["piano", "bass", "melody", "drums"],
            ["overdrive_guitar", "piano", "bass", "drums"],
            ["guzheng", "flute", "cello", "melody"],
        ]
        for tracks in ensembles:
            res = arrange_from_vocal(
                plan,
                score,
                prompt="完整伴奏编制",
                vocal_track_role="track-1",
                tracks_override=tracks,
                composer=None,
            )
            for trk in res["score"]["tracks"]:
                self.assertGreater(len(trk["notes"]), 0, f"Track {trk['role']} was empty for {tracks}")

        # 2. Partial empty MIDI-GPT response: piano has notes, bass & flute return []
        class _PartialClient:
            enabled = True
            use_for_generate = True
            fallback_to_arrange = True

            def compose_section(self, p, s, *, first_bar, last_bar, target_tracks, **kwargs):
                out = copy.deepcopy(s)
                for trk in out["tracks"]:
                    if trk["role"] == "piano":
                        trk["notes"] = [{"id": "p-1", "pitch": 60, "tick": 0, "duration": 960, "velocity": 80}]
                    elif trk["role"] in target_tracks:
                        trk["notes"] = []
                return out, "track_ar"

        composer = ScoreComposer(_PartialClient())
        res_partial = arrange_from_vocal(
            plan,
            score,
            prompt="钢琴、贝斯和长笛",
            vocal_track_role="track-1",
            tracks_override=["piano", "bass", "flute"],
            composer=composer,
        )
        self.assertEqual(res_partial["engine"], "hybrid")
        self.assertTrue(any("未为部分轨道生成音符" in w for w in res_partial["warnings"]))
        for trk in res_partial["score"]["tracks"]:
            self.assertGreater(len(trk["notes"]), 0, f"Partial MIDI-GPT track {trk['role']} ended up empty")

        # 3. ScoreComposer.generate_tracks backfills any newly added track left empty by MIDI-GPT
        class _EmptyNewTrackClient:
            enabled = True
            use_for_generate = True
            fallback_to_arrange = True

            def generate_tracks(self, p, s, new_roles, **kwargs):
                return copy.deepcopy(s)

        comp_gen = ScoreComposer(_EmptyNewTrackClient())
        score_with_empty = copy.deepcopy(score)
        score_with_empty["tracks"].append({"role": "piano", "name": "钢琴", "instrument": None, "muted": False, "notes": []})
        plan_with_piano = {**plan, "tracks": ["track-1", "piano"]}
        merged_gen = comp_gen.generate_tracks(plan_with_piano, score_with_empty, ["piano"], condition_on_vocal=True)
        piano_gen = next(t for t in merged_gen["tracks"] if t["role"] == "piano")
        self.assertGreater(len(piano_gen["notes"]), 0)

        # 4. apply_edits add_track(compose=True) alongside active vocal conditions on vocal and stays non-empty
        seen_cond = []

        class _SpyClient:
            enabled = True
            use_for_generate = True
            fallback_to_arrange = True

            def generate_tracks(self, p, s, new_roles, **kwargs):
                seen_cond.append(kwargs.get("condition_on_vocal"))
                return copy.deepcopy(s)

        _, added_score = apply_edits(
            plan,
            score,
            [{"type": "add_track", "instrument": "steel_guitar", "compose": True}],
            composer=ScoreComposer(_SpyClient()),
        )
        self.assertEqual(seen_cond, [True])
        self.assertTrue(all(len(t["notes"]) > 0 for t in added_score["tracks"]))

    def test_http_compose_recompose_and_arrange_endpoints(self):
        store = ProjectStore(":memory:")
        self.addCleanup(store.close)
        proj = store.create("完整链路项目", lyrics_draft={"raw_text": SAMPLE_LYRICS})
        server = WorkbenchServer(("127.0.0.1", 0), RemotePlanner.empty(), store, local_midi=LocalMidiClient(enabled=False))
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"

        with urlopen(Request(f"{base}/api/vocal/compose-from-lyrics", data=json.dumps({
            "project_id": proj.id,
            "draft": None,
            "compose_mode": "ai",
            "commit": False,
        }).encode()), timeout=5) as resp:
            composed = json.load(resp)
            self.assertEqual(composed["mode"], "local_fallback")
            self.assertFalse(composed["committed"])

        with urlopen(Request(f"{base}/api/vocal/recompose-phrase", data=json.dumps({
            "plan": composed["plan"],
            "score": composed["score"],
            "track_role": composed["track_role"],
            "phrase_index": 0,
            "compose_mode": "local",
        }).encode()), timeout=5) as resp:
            recomp = json.load(resp)
            self.assertEqual(recomp["phrase_id"], "phrase-1")

        vocal_before = copy.deepcopy(recomp["score"]["tracks"][0])
        with urlopen(Request(f"{base}/api/arrange/from-vocal", data=json.dumps({
            "project_id": proj.id,
            "prompt": "温柔的城市民谣，木吉他分解和弦和贝斯",
            "draft": {"plan": recomp["plan"], "score": recomp["score"]},
            "commit": True,
            "expected_version": 0,
        }).encode()), timeout=5) as resp:
            self.assertEqual(resp.status, 201)
            arranged = json.load(resp)
            self.assertTrue(arranged["committed"])
            self.assertEqual(arranged["version"], 1)
            vocal_after = next(t for t in arranged["score"]["tracks"] if t["role"] == composed["track_role"])
            self.assertEqual(vocal_after, vocal_before)


class AssistantWorkflowIntegrationTests(unittest.TestCase):
    def test_assistant_context_and_blank_project_compose_then_arrange(self):
        draft = {"raw_text": SAMPLE_LYRICS, "theme": "重逢", "style_hint": "pop", "rhyme_scheme": "", "updated_at": ""}
        ctx = _build_assistant_context(None, lyrics_draft=draft)
        self.assertTrue(ctx["lyrics_draft"]["has_draft"])
        self.assertEqual(ctx["workflow_stage"], "lyrics_draft_only")
        msgs = build_messages("帮我谱曲", None, [], 64000, assistant_context=ctx)
        self.assertIn("lyrics_draft_only", msgs[0]["content"])
        self.assertIn("compose_vocal_from_lyrics", msgs[0]["content"])

        store = ProjectStore(":memory:")
        self.addCleanup(store.close)
        proj = store.create("对话词生曲项目", lyrics_draft={"raw_text": SAMPLE_LYRICS})
        planner = _StubPlanner(plan_reply={
            "type": "edit",
            "summary": "先根据词稿生成人声轨，再围绕人声编曲",
            "operations": [
                {"type": "compose_vocal_from_lyrics", "compose_mode": "local", "vocal_range": "female"},
                {"type": "arrange_for_vocal", "prompt": "流行钢琴贝斯和鼓"},
            ],
        })
        server = WorkbenchServer(("127.0.0.1", 0), planner, store, local_midi=LocalMidiClient(enabled=False))
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        url = f"http://127.0.0.1:{server.server_port}/api/projects/{proj.id}/messages"
        with urlopen(Request(url, data=json.dumps({"text": "按词稿写歌并编曲", "session_id": proj.id, "commit": False, "draft": None}).encode()), timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            body = json.load(resp)
            self.assertEqual(body["type"], "edit")
            tracks = body["score"]["tracks"]
            vocal_tracks = [t for t in tracks if (t.get("instrument") or t.get("role")) == "vocal"]
            self.assertEqual(len(vocal_tracks), 1)
            self.assertGreater(len(vocal_tracks[0]["notes"]), 0)
            self.assertTrue(any((t.get("instrument") or t.get("role")) != "vocal" and t["notes"] for t in tracks))
            # Verify blank project did NOT inject unwanted default melody before composing vocal
            self.assertNotIn("melody", [t["role"] for t in tracks])

    def test_apply_edits_rejects_empty_lyrics_when_no_draft(self):
        with self.assertRaises(ValueError):
            apply_edits({}, {}, [{"type": "compose_vocal_from_lyrics"}])


if __name__ == "__main__":
    unittest.main()
