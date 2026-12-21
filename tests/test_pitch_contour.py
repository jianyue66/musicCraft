"""Unit tests for AI vocal pitch envelope synthesis, editing tool, and HTTP endpoint."""

import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from musiccraft.editing import EditError, apply_edits, validate_score
from musiccraft.local_midi import LocalMidiClient
from musiccraft.midi import PPQ
from musiccraft.pitch_contour import (
    CONTOUR_STYLES,
    extract_mandarin_tone,
    generate_track_pitch_envelopes,
    interpolate_anchors_pchip,
    synthesize_note_pitch_envelope,
)
from musiccraft.projects import ProjectStore
from musiccraft.remote_planner import EDIT_PROMPT, _validate_response
from musiccraft.rhyme import RhymeBook
from musiccraft.server import WorkbenchServer, _build_assistant_context
from musiccraft.voice import PITCH_ENVELOPE_SIZE


def _sample_vocal_plan_and_score():
    plan = {
        "tempo": 120,
        "key": "C",
        "mode": "major",
        "meter": [4, 4],
        "bars": 4,
        "style": "pop",
        "tracks": ["track-1"],
        "warnings": [],
    }
    notes = [
        {"id": "v-1", "pitch": 60, "tick": 0, "duration": 240, "velocity": 90, "vocal": {"lyric": "春", "glide_in": -120}},
        {"id": "v-2", "pitch": 67, "tick": 240, "duration": 240, "velocity": 92, "vocal": {"lyric": "风"}},
        {"id": "v-3", "pitch": 65, "tick": 480, "duration": 480, "velocity": 92, "vocal": {"lyric": "来"}},
        {"id": "v-4", "pitch": 64, "tick": 960, "duration": 960, "velocity": 95, "vocal": {"lyric": "去", "vibrato_depth": 40, "vibrato_rate": 5.5}},
        {"id": "v-5", "pitch": 62, "tick": 3840, "duration": 480, "velocity": 90, "vocal": {"lyric": "好"}},
        {"id": "v-6", "pitch": 60, "tick": 4320, "duration": 960, "velocity": 90, "vocal": {"lyric": "-"}},
    ]
    score = {
        "ppq": PPQ,
        "length_ticks": 4 * 4 * PPQ,
        "tracks": [
            {
                "role": "track-1",
                "name": "主唱",
                "notes": notes,
                "instrument": "vocal",
                "muted": False,
                "voice_engine": "synth",
                "root_pitch": 60,
            }
        ],
    }
    return plan, score


class PitchContourEngineTests(unittest.TestCase):
    def test_pchip_monotone_and_bounds(self):
        curve = interpolate_anchors_pchip([[0.0, -300], [0.25, 0], [1.0, 0]])
        self.assertEqual(len(curve), PITCH_ENVELOPE_SIZE)
        self.assertTrue(all(type(v) is int and -1200 <= v <= 1200 for v in curve))
        self.assertEqual(curve[0], -300)
        # Monotone climb from -300 to 0 without overshooting above 0
        self.assertTrue(all(curve[i] <= curve[i + 1] for i in range(16)))
        self.assertTrue(all(v <= 0 for v in curve))
        self.assertEqual(curve[-1], 0)

        with self.assertRaises(ValueError):
            interpolate_anchors_pchip([[1.5, 0]])
        with self.assertRaises(ValueError):
            interpolate_anchors_pchip([[0.2, 2000]])

    def test_extract_mandarin_tone(self):
        self.assertEqual(extract_mandarin_tone("春"), 1)
        self.assertEqual(extract_mandarin_tone("来"), 2)
        self.assertEqual(extract_mandarin_tone("好"), 3)
        self.assertEqual(extract_mandarin_tone("去"), 4)
        self.assertEqual(extract_mandarin_tone("绿", "lv4"), 4)
        self.assertIsNone(extract_mandarin_tone("-"))

    def test_context_aware_synthesis_and_styles(self):
        prev_n = {"id": "n0", "pitch": 60, "tick": 0, "duration": 240}
        jump_up = {"id": "n1", "pitch": 67, "tick": 240, "duration": 240, "vocal": {"lyric": "风"}}
        long_end = {"id": "n2", "pitch": 64, "tick": 480, "duration": 960, "vocal": {"lyric": "去"}}

        # Upward jump should enter below target pitch and settle toward 0
        env_jump = synthesize_note_pitch_envelope(jump_up, prev_note=prev_n, style="natural", tempo=120, ppq=480)
        self.assertLess(env_jump[0], -100)
        self.assertGreater(abs(env_jump[0]), abs(env_jump[32]))

        # Phrase end long note should have tail release fall
        env_end = synthesize_note_pitch_envelope(long_end, prev_note=jump_up, is_phrase_end=True, style="ballad", tempo=120, ppq=480)
        self.assertLess(env_end[-1], -100)

        # Clean resets to zeros
        self.assertEqual(synthesize_note_pitch_envelope(long_end, style="clean"), [0] * PITCH_ENVELOPE_SIZE)

        # All styles produce valid 65-int curves
        _, score = _sample_vocal_plan_and_score()
        notes = score["tracks"][0]["notes"]
        for style in CONTOUR_STYLES:
            envs = generate_track_pitch_envelopes(notes, style=style, intensity=1.1, tempo=120, ppq=480)
            self.assertEqual(set(envs.keys()), {n["id"] for n in notes})
            for curve in envs.values():
                self.assertEqual(len(curve), PITCH_ENVELOPE_SIZE)
                self.assertTrue(all(type(v) is int and -1200 <= v <= 1200 for v in curve))


class DrawPitchEnvelopeEditTests(unittest.TestCase):
    def test_draw_pitch_envelope_tool_and_validation(self):
        self.assertIn("draw_pitch_envelope", EDIT_PROMPT)
        plan, score = _sample_vocal_plan_and_score()

        # Phrase 1 styled with cry, resetting scalar glide/vibrato so they don't double-stack
        plan, score = apply_edits(plan, score, [{
            "type": "draw_pitch_envelope",
            "track": "track-1",
            "phrase_indices": [1],
            "style": "cry",
            "intensity": 1.2,
            "reset_scalars": True,
        }])
        notes_by_id = {n["id"]: n for n in score["tracks"][0]["notes"]}
        self.assertEqual(len(notes_by_id["v-1"]["vocal"]["pitch_envelope"]), PITCH_ENVELOPE_SIZE)
        self.assertEqual(notes_by_id["v-1"]["vocal"]["glide_in"], 0)
        self.assertEqual(notes_by_id["v-4"]["vocal"]["vibrato_depth"], 0)
        self.assertNotIn("pitch_envelope", notes_by_id["v-5"].get("vocal", {}))
        validate_score(plan, score)

        # Per-note sparse anchors
        plan, score = apply_edits(plan, score, [{
            "type": "draw_pitch_envelope",
            "track": "track-1",
            "note_ids": ["v-5"],
            "notes_anchors": {"v-5": [[0.0, -240], [0.3, 0], [0.7, 90], [1.0, -150]]},
        }])
        notes_by_id = {n["id"]: n for n in score["tracks"][0]["notes"]}
        v5_env = notes_by_id["v-5"]["vocal"]["pitch_envelope"]
        self.assertEqual(v5_env[0], -240)
        self.assertEqual(v5_env[-1], -150)
        validate_score(plan, score)

        # Clean style removes pitch_envelope
        plan, score = apply_edits(plan, score, [{
            "type": "draw_pitch_envelope",
            "track": "track-1",
            "note_ids": ["v-5"],
            "style": "clean",
        }])
        notes_by_id = {n["id"]: n for n in score["tracks"][0]["notes"]}
        self.assertNotIn("pitch_envelope", notes_by_id["v-5"]["vocal"])

        # Planner response validator accepts draw_pitch_envelope edit
        _validate_response({
            "type": "edit",
            "summary": "为人声第一句绘制哭腔包络",
            "operations": [{"type": "draw_pitch_envelope", "track": "track-1", "phrase_indices": [1], "style": "cry"}],
        })

        with self.assertRaises(EditError):
            apply_edits(plan, score, [{"type": "draw_pitch_envelope", "track": "track-1", "style": "unknown"}])


class EnvelopeAutoEndpointTests(unittest.TestCase):
    def test_auto_envelope_endpoint_local_and_ai_modes(self):
        class FakePlanner:
            endpoint = "https://example.com"
            api_key = "test-key"
            model = "fake"
            timeout = 10.0
            provider = "openai"
            context_limit = 32000
            max_tokens = 2048

            def chat_json(self, messages):
                return {
                    "style": "rnb",
                    "intensity": 1.1,
                    "notes_anchors": {"v-4": [[0.0, 0], [0.5, 180], [1.0, -120]]},
                    "summary": "长音加入 R&B 转音与落音",
                }

            def public_config(self):
                return {"provider": "openai", "base_url": self.endpoint, "model": self.model, "api_key_configured": True}

        with tempfile.TemporaryDirectory() as tmp:
            store = ProjectStore(Path(tmp) / "projects")
            server = WorkbenchServer(("127.0.0.1", 0), FakePlanner(), store, local_midi=LocalMidiClient(enabled=False))
            self.addCleanup(server.server_close)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(server.shutdown)

            _, score = _sample_vocal_plan_and_score()
            notes = score["tracks"][0]["notes"]
            url = f"http://127.0.0.1:{server.server_port}/api/vocal/envelope/auto"

            # 1. Local phrase scope (phrase 1 has v-1..v-4)
            req = Request(
                url,
                data=json.dumps({
                    "notes": notes,
                    "scope": "phrase",
                    "active_note_id": "v-2",
                    "style": "ballad",
                    "intensity": 1.0,
                    "tempo": 120,
                    "ppq": 480,
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data["mode"], "local")
            self.assertEqual(set(data["envelopes"].keys()), {"v-1", "v-2", "v-3", "v-4"})
            self.assertEqual(len(data["envelopes"]["v-2"]), PITCH_ENVELOPE_SIZE)

            # 2. AI hint mode (calls FakePlanner.chat_json and returns interpolated curves)
            req_ai = Request(
                url,
                data=json.dumps({
                    "notes": notes,
                    "scope": "note",
                    "active_note_id": "v-4",
                    "style": "natural",
                    "intensity": 1.0,
                    "hint": "尾音加 R&B 转音",
                    "tempo": 120,
                    "ppq": 480,
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req_ai) as resp:
                self.assertEqual(resp.status, 200)
                ai_data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(ai_data["mode"], "ai")
            self.assertEqual(ai_data["style"], "rnb")
            self.assertEqual(set(ai_data["envelopes"].keys()), {"v-4"})
            self.assertEqual(ai_data["envelopes"]["v-4"][-1], -132)  # -120 * 1.1

            # 3. Invalid intensity returns 400
            req_bad = Request(
                url,
                data=json.dumps({"notes": notes, "scope": "track", "intensity": 9.0}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(HTTPError) as ctx:
                urlopen(req_bad)
            self.assertEqual(ctx.exception.code, 400)

    def test_build_assistant_context_survives_missing_rhyme_db(self):
        plan, score = _sample_vocal_plan_and_score()
        with tempfile.TemporaryDirectory() as tmp:
            missing_rhyme = RhymeBook(Path(tmp) / "missing_xinyun.sqlite3")
            ctx = _build_assistant_context(
                {"plan": plan, "score": score},
                active_track="track-1",
                rhyme_book=missing_rhyme,
            )
        self.assertEqual(ctx["active_track"], "track-1")
        self.assertEqual(len(ctx["vocal_analysis"]), 1)
        self.assertEqual(ctx["vocal_analysis"][0]["phrases"][0]["text"], "春风来去")


if __name__ == "__main__":
    unittest.main()
