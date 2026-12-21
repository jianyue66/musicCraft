"""Unit tests for Batch 1 AI assistant track tools, vocal tools, context injection, and reply mode."""

import json
import threading
import unittest
from dataclasses import asdict
from urllib.request import Request, urlopen

from musiccraft.editing import EditError, apply_edits, validate_score
from musiccraft.local_midi import LocalMidiClient
from musiccraft.midi import PPQ, arrange, encode_midi
from musiccraft.planner import MusicPlan
from musiccraft.projects import ProjectStore
from musiccraft.remote_planner import _validate_response, build_messages
from musiccraft.server import WorkbenchServer
from musiccraft.voice import PITCH_ENVELOPE_SIZE


def _base_plan_and_score():
    plan = {
        "tempo": 100,
        "key": "C",
        "mode": "major",
        "meter": [4, 4],
        "bars": 4,
        "style": "pop",
        "tracks": ["piano", "bass", "melody"],
        "warnings": [],
    }
    plan_obj = MusicPlan(100, "C", "major", (4, 4), 4, "pop", ("piano", "bass", "melody"), ())
    score = asdict(arrange(plan_obj))
    return plan, score


def _vocal_plan_and_score():
    plan = {
        "tempo": 120,
        "key": "C",
        "mode": "major",
        "meter": [4, 4],
        "bars": 4,
        "style": "pop",
        "tracks": ["piano", "track-1"],
        "warnings": [],
    }
    # Two phrases: phrase 1 (bar 1, 4 notes, last is long 960), phrase 2 (bar 3, 3 notes)
    vocal_notes = [
        {"id": "v-1", "pitch": 48, "tick": 0, "duration": 240, "velocity": 90},
        {"id": "v-2", "pitch": 50, "tick": 240, "duration": 240, "velocity": 90},
        {"id": "v-3", "pitch": 52, "tick": 480, "duration": 240, "velocity": 90},
        {"id": "v-4", "pitch": 55, "tick": 720, "duration": 960, "velocity": 95},
        {"id": "v-5", "pitch": 52, "tick": 3840, "duration": 240, "velocity": 90},
        {"id": "v-6", "pitch": 50, "tick": 4080, "duration": 240, "velocity": 90},
        {"id": "v-7", "pitch": 48, "tick": 4320, "duration": 960, "velocity": 95},
    ]
    score = {
        "ppq": PPQ,
        "length_ticks": 4 * 4 * PPQ,
        "tracks": [
            {"role": "piano", "name": "钢琴", "notes": [{"id": "p-1", "pitch": 60, "tick": 0, "duration": 480, "velocity": 80}], "instrument": None, "muted": False},
            {"role": "track-1", "name": "主唱", "notes": vocal_notes, "instrument": "vocal", "muted": False, "voice_engine": "synth", "root_pitch": 60},
        ],
    }
    return plan, score


class TrackToolsTests(unittest.TestCase):
    def test_add_rename_reorder_mute_solo_clone_clear_remove(self):
        plan, score = _base_plan_and_score()
        # Add second piano track -> gets track-1, plus empty vocal track -> gets track-2
        plan, score = apply_edits(plan, score, [
            {"type": "add_track", "instrument": "piano", "name": "副钢琴"},
            {"type": "add_track", "instrument": "vocal", "name": "主唱", "index": 0},
        ])
        self.assertEqual(plan["tracks"], ["track-2", "piano", "bass", "melody", "track-1"])
        self.assertEqual(score["tracks"][0]["instrument"], "vocal")
        self.assertEqual(score["tracks"][0]["name"], "主唱")
        validate_score(plan, score)

        # Rename & address by unique name
        plan, score = apply_edits(plan, score, [
            {"type": "rename_track", "track": "melody", "name": "主奏弦乐"},
            {"type": "set_track_mute", "track": "主奏弦乐", "muted": True},
        ])
        melody = next(t for t in score["tracks"] if t["role"] == "melody")
        self.assertEqual(melody["name"], "主奏弦乐")
        self.assertTrue(melody["muted"])

        # Solo tracks and unsolo
        plan, score = apply_edits(plan, score, [{"type": "solo_tracks", "tracks": ["piano", "主唱"]}])
        muted_map = {t["role"]: t["muted"] for t in score["tracks"]}
        self.assertFalse(muted_map["piano"])
        self.assertFalse(muted_map["track-2"])
        self.assertTrue(muted_map["bass"])
        self.assertTrue(muted_map["melody"])

        plan, score = apply_edits(plan, score, [{"type": "solo_tracks", "tracks": []}])
        self.assertTrue(all(not t["muted"] for t in score["tracks"]))

        # Reorder tracks
        plan, score = apply_edits(plan, score, [{"type": "reorder_tracks", "track": "bass", "direction": "top"}])
        self.assertEqual(plan["tracks"][0], "bass")

        # Clone track with transpose & new instrument
        orig_melody_pitches = [n["pitch"] for n in melody["notes"]]
        plan, score = apply_edits(plan, score, [
            {"type": "clone_track", "track": "melody", "name": "高八度小提琴", "instrument": "violin", "transpose": 12},
        ])
        violin = next(t for t in score["tracks"] if t["name"] == "高八度小提琴")
        self.assertEqual(violin["instrument"] or violin["role"], "violin")
        self.assertEqual([n["pitch"] for n in violin["notes"]], [min(127, p + 12) for p in orig_melody_pitches])
        validate_score(plan, score)

        # Clear track (bars and full, including empty track)
        plan, score = apply_edits(plan, score, [
            {"type": "clear_track", "track": "piano", "bars": [1, 2]},
            {"type": "clear_track", "track": "track-2"},
        ])
        bar_ticks = 4 * PPQ
        piano = next(t for t in score["tracks"] if t["role"] == "piano")
        self.assertTrue(all(n["tick"] >= 2 * bar_ticks for n in piano["notes"]))

        # Remove track
        plan, score = apply_edits(plan, score, [{"type": "remove_track", "track": "track-1"}])
        self.assertNotIn("track-1", plan["tracks"])
        validate_score(plan, score)

    def test_add_vocal_track_then_address_as_vocal_and_compose(self):
        from musiccraft.composer import ScoreComposer

        plan, score = _base_plan_and_score()
        composer = ScoreComposer(LocalMidiClient(enabled=False))

        # Pattern 1: add_track(vocal) + insert_notes(track="vocal") + compose_section(tracks=["vocal"]) in one batch
        plan1, score1 = apply_edits(
            plan,
            score,
            [
                {"type": "add_track", "instrument": "vocal", "name": "主唱"},
                {"type": "insert_notes", "track": "vocal", "notes": [{"id": "n1", "pitch": 64, "tick": 0, "duration": 480, "velocity": 90}]},
                {"type": "compose_section", "tracks": ["vocal"], "bars": "all", "allow_vocal_overwrite": True},
            ],
            composer=composer,
        )
        vocal1 = next(t for t in score1["tracks"] if (t.get("instrument") or t["role"]) == "vocal")
        self.assertGreater(len(vocal1["notes"]), 0)
        validate_score(plan1, score1)

        # Pattern 2: add_track(vocal, compose=True) generates melody notes directly
        plan2, score2 = apply_edits(
            plan,
            score,
            [{"type": "add_track", "instrument": "vocal", "name": "人声旋律", "compose": True}],
            composer=composer,
        )
        vocal2 = next(t for t in score2["tracks"] if (t.get("instrument") or t["role"]) == "vocal")
        self.assertGreater(len(vocal2["notes"]), 0)
        validate_score(plan2, score2)

    def test_vocal_monophony_deduplicates_chords_and_trims_overlaps(self):
        from musiccraft.local_midi import merge_infilled_score

        plan, score = _vocal_plan_and_score()
        # Inject polyphonic chord + overlapping tail into vocal track via merge_infilled_score
        merged = merge_infilled_score(
            score,
            {
                "track-1": [
                    {"pitch": 60, "tick": 0, "duration": 960, "velocity": 80},
                    {"pitch": 64, "tick": 0, "duration": 960, "velocity": 80},
                    {"pitch": 67, "tick": 0, "duration": 960, "velocity": 80},
                    {"pitch": 65, "tick": 480, "duration": 480, "velocity": 85},
                ]
            },
            0,
            score["length_ticks"],
        )
        v_notes = merged["tracks"][1]["notes"]
        self.assertEqual(len(v_notes), 2)
        self.assertEqual(v_notes[0]["pitch"], 67)
        self.assertEqual(v_notes[0]["duration"], 480)  # trimmed to next note start
        self.assertEqual(v_notes[1]["pitch"], 65)
        self.assertEqual(v_notes[1]["tick"], 480)
        validate_score(plan, merged)


class VocalToolsTests(unittest.TestCase):
    def test_set_voice_config_by_bank_name(self):
        plan, score = _vocal_plan_and_score()
        banks = [{"id": "0123456789abcdef0123456789abcdef", "name": "Chiaki", "engine": "diffsinger", "languages": ["zh"]}]
        plan, score = apply_edits(
            plan, score,
            [{"type": "set_voice_config", "track": "track-1", "voice_bank": "chiaki", "root_pitch": 62}],
            voice_banks=banks,
        )
        vocal = score["tracks"][1]
        self.assertEqual(vocal["voice_bank"], "0123456789abcdef0123456789abcdef")
        self.assertEqual(vocal["voice_engine"], "diffsinger")
        self.assertEqual(vocal["root_pitch"], 62)
        validate_score(plan, score)

        with self.assertRaises(EditError):
            apply_edits(plan, score, [{"type": "set_voice_config", "track": "piano", "root_pitch": 60}])
        with self.assertRaises(EditError):
            apply_edits(plan, score, [{"type": "set_voice_config", "track": "track-1", "voice_engine": "utau"}])

    def test_validate_score_checks_vocal_role_with_none_instrument(self):
        plan, score = _vocal_plan_and_score()
        plan["tracks"] = ["piano", "vocal"]
        score["tracks"][1]["role"] = "vocal"
        score["tracks"][1]["instrument"] = None
        score["tracks"][1]["voice_engine"] = "invalid_engine"
        with self.assertRaises(ValueError):
            validate_score(plan, score)

        # Legacy "utau" tracks migrate gracefully on validation
        score["tracks"][1]["voice_engine"] = "utau"
        validate_score(plan, score)
        self.assertEqual(score["tracks"][1]["voice_engine"], "synth")

    def test_fill_lyrics_and_set_vocal_clear_and_sustain(self):
        plan, score = _vocal_plan_and_score()
        plan, score = apply_edits(plan, score, [
            {"type": "fill_lyrics", "track": "track-1", "phrases": {"1": "晨风拂", "2": "山岗"}},
        ])
        notes = score["tracks"][1]["notes"]
        # Phrase 1 has 4 slots for 3 chars -> auto sustain '-' appended
        self.assertEqual([n["vocal"]["lyric"] for n in notes[:4]], ["晨", "风", "拂", "-"])
        self.assertEqual([n["vocal"]["lyric"] for n in notes[4:]], ["山", "岗", "-"])
        validate_score(plan, score)

        # Clear bar 3-4 lyrics
        plan, score = apply_edits(plan, score, [
            {"type": "fill_lyrics", "track": "track-1", "bars": [3, 4], "clear": True},
        ])
        notes = score["tracks"][1]["notes"]
        self.assertEqual(notes[0]["vocal"]["lyric"], "晨")
        self.assertTrue(all("vocal" not in n or "lyric" not in n["vocal"] for n in notes[4:]))

        # set_vocal supports explicit "" clear while preserving "-" skip semantics
        plan, score = apply_edits(plan, score, [
            {"type": "set_vocal", "track": "track-1", "selection": {"bars": [1, 1]}, "lyrics": ["", "-", "光", ""]},
        ])
        notes = score["tracks"][1]["notes"]
        self.assertNotIn("vocal", notes[0])
        self.assertEqual(notes[1]["vocal"]["lyric"], "风")
        self.assertEqual(notes[2]["vocal"]["lyric"], "光")
        validate_score(plan, score)

    def test_harmonize_vocal_fit_range_and_shape_expression(self):
        plan, score = _vocal_plan_and_score()
        # Fill lyrics, fit female range (C3-G3 -> C4-G4), harmonize third_up, shape expression
        plan, score = apply_edits(plan, score, [
            {"type": "fill_lyrics", "track": "track-1", "phrases": {"1": "晨风拂过", "2": "山岗晚"}},
            {"type": "fit_vocal_range", "track": "track-1", "preset": "female", "mode": "track"},
            {"type": "harmonize_vocal", "track": "track-1", "interval": "third_up", "name": "高三度和声"},
            {"type": "shape_vocal_expression", "track": "track-1", "preset": "pop_expressive"},
        ])
        lead = score["tracks"][1]
        harmony = score["tracks"][2]
        # Lead shifted +12 from [48, 50, 52, 55, ...] -> [60, 62, 64, 67, ...]
        self.assertEqual([n["pitch"] for n in lead["notes"][:4]], [60, 62, 64, 67])
        # Harmony diatonic third up in C major: C4->E4(64), D4->F4(65), E4->G4(67), G4->B4(71)
        self.assertEqual([n["pitch"] for n in harmony["notes"][:4]], [64, 65, 67, 71])
        self.assertEqual([n["vocal"]["lyric"] for n in harmony["notes"][:4]], ["晨", "风", "拂", "过"])
        self.assertLess(harmony["notes"][0]["velocity"], lead["notes"][0]["velocity"])

        # Expression shaping: scoop on first note, fall + vibrato on phrase-end note
        first_env = lead["notes"][0]["vocal"]["pitch_envelope"]
        last_p1_env = lead["notes"][3]["vocal"]["pitch_envelope"]
        self.assertEqual(len(first_env), PITCH_ENVELOPE_SIZE)
        self.assertLess(first_env[0], 0)
        self.assertEqual(first_env[32], 0)
        self.assertLess(last_p1_env[-1], 0)
        self.assertGreater(lead["notes"][3]["vocal"]["vibrato_depth"], 0)
        validate_score(plan, score)

        # Clean preset resets expression
        plan, score = apply_edits(plan, score, [
            {"type": "shape_vocal_expression", "track": "track-1", "preset": "clean"},
        ])
        self.assertNotIn("pitch_envelope", score["tracks"][1]["notes"][0]["vocal"])
        self.assertEqual(score["tracks"][1]["notes"][3]["vocal"]["vibrato_depth"], 0)
        validate_score(plan, score)


class PlannerAndServerReplyTests(unittest.TestCase):
    def test_validate_reply_and_edit_summary(self):
        self.assertEqual(_validate_response({"type": "reply", "reply": "主唱音域偏低，建议升八度。"})["type"], "reply")
        with self.assertRaises(ValueError):
            _validate_response({"type": "reply", "reply": "   "})
        validated = _validate_response({
            "type": "edit",
            "summary": "已将主唱升高八度并添加高三度和声",
            "operations": [{"type": "fit_vocal_range", "track": "track-1", "preset": "female"}],
        })
        self.assertEqual(validated["summary"], "已将主唱升高八度并添加高三度和声")

    def test_build_messages_injects_assistant_context(self):
        plan, score = _vocal_plan_and_score()
        msgs = build_messages(
            "帮我检查当前轨有没有倒字",
            {"plan": plan, "score": score},
            [],
            64000,
            assistant_context={
                "active_track": "track-1",
                "voice_banks": [{"id": "0123456789abcdef0123456789abcdef", "name": "Chiaki", "engine": "diffsinger", "languages": ["zh"]}],
                "vocal_analysis": [{"role": "track-1", "pitch_range": [48, 55], "phrases": []}],
            },
        )
        system_content = msgs[0]["content"]
        self.assertIn("Active selected track in UI: track-1", system_content)
        self.assertIn("Chiaki", system_content)
        self.assertIn("Vocal tracks lyric/rhyme/range analysis", system_content)

    def test_server_reply_and_active_track_flow(self):
        store = ProjectStore(":memory:")
        self.addCleanup(store.close)
        project = store.create("Assistant Test")
        plan, score = _vocal_plan_and_score()
        plan_obj = MusicPlan(plan["tempo"], plan["key"], plan["mode"], tuple(plan["meter"]), plan["bars"], plan["style"], tuple(plan["tracks"]), ())
        from musiccraft.server import _score_from_dict
        midi = encode_midi(plan_obj, _score_from_dict(score))
        store.save_version(project.id, "init", plan, score, midi)

        captured = {}

        class FakePlanner:
            api_key = "test-key"
            context_limit = 64000

            def __init__(self, responses):
                self._responses = list(responses)

            def plan(self, text, current=None, history=None, *, local_midi_info=None, assistant_context=None):
                captured["last_context"] = assistant_context
                return self._responses.pop(0)

        fake_planner = FakePlanner([
            {"type": "reply", "reply": "当前主唱轨音域为 C3–G3，整体偏低，建议升高一个八度。"},
            {
                "type": "edit",
                "summary": "已将主唱适配到女声适唱音域",
                "operations": [{"type": "fit_vocal_range", "track": "track-1", "preset": "female"}],
            },
        ])
        server = WorkbenchServer(("127.0.0.1", 0), fake_planner, store, local_midi=LocalMidiClient(enabled=False))
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        url = f"http://127.0.0.1:{server.server_port}/api/projects/{project.id}/messages"
        req1 = Request(
            url,
            data=json.dumps({"text": "分析一下当前轨音域", "session_id": project.id, "version": 1, "active_track": "track-1"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req1) as resp:
            self.assertEqual(resp.status, 200)
            body = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(body["type"], "reply")
        self.assertIn("C3–G3", body["reply"])
        self.assertEqual(captured["last_context"]["active_track"], "track-1")
        self.assertEqual(captured["last_context"]["vocal_analysis"][0]["pitch_range"], [48, 55])
        # Reply does not bump version
        self.assertIsNone(store.version(project.id, 2))

        req2 = Request(
            url,
            data=json.dumps({"text": "把当前轨升到女声音域", "session_id": project.id, "version": 1, "active_track": "track-1"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req2) as resp:
            self.assertEqual(resp.status, 201)
            body2 = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(body2["version"], 2)
        self.assertEqual(body2["summary"], "已将主唱适配到女声适唱音域")
        v2 = store.version(project.id, 2)
        self.assertEqual(v2["score"]["tracks"][1]["notes"][0]["pitch"], 60)


class Batch2ToolsTests(unittest.TestCase):
    def test_set_track_mix_and_midi_export(self):
        from io import BytesIO
        from mido import MidiFile
        from musiccraft.server import _plan_from_dict, _score_from_dict

        plan, score = _base_plan_and_score()
        plan, score = apply_edits(plan, score, [
            {"type": "set_track_mix", "track": "piano", "volume": 80, "pan": -40},
            {"type": "set_track_mix", "tracks": ["bass", "melody"], "volume_delta": -25, "pan": 30},
        ])
        validate_score(plan, score)
        piano = next(t for t in score["tracks"] if t["role"] == "piano")
        bass = next(t for t in score["tracks"] if t["role"] == "bass")
        self.assertEqual(piano["volume"], 80)
        self.assertEqual(piano["pan"], -40)
        self.assertEqual(bass["volume"], 75)
        self.assertEqual(bass["pan"], 30)

        midi_bytes = encode_midi(_plan_from_dict(plan), _score_from_dict(score))
        mid = MidiFile(file=BytesIO(midi_bytes))
        piano_ccs = [(m.control, m.value) for m in mid.tracks[1] if m.type == "control_change"]
        self.assertIn((7, 80), piano_ccs)
        self.assertTrue(any(ctrl == 10 and val < 64 for ctrl, val in piano_ccs))

        with self.assertRaises(EditError):
            apply_edits(plan, score, [{"type": "set_track_mix", "track": "piano", "volume": 200}])
        with self.assertRaises(EditError):
            apply_edits(plan, score, [{"type": "set_track_mix", "track": "piano", "pan": -120}])

    def test_transpose_project_keeps_drums_and_updates_key(self):
        plan = {
            "tempo": 110, "key": "C", "mode": "major", "meter": [4, 4],
            "bars": 2, "style": "pop", "tracks": ["piano", "drums"], "warnings": [],
        }
        score = {
            "ppq": PPQ, "length_ticks": 2 * 4 * PPQ,
            "tracks": [
                {"role": "piano", "name": "钢琴", "instrument": None, "muted": False,
                 "notes": [{"id": "p1", "pitch": 60, "tick": 0, "duration": 480, "velocity": 80}]},
                {"role": "drums", "name": "鼓组", "instrument": None, "muted": False,
                 "notes": [{"id": "d1", "pitch": 36, "tick": 0, "duration": 240, "velocity": 100}]},
            ],
        }
        plan1, score1 = apply_edits(plan, score, [{"type": "transpose_project", "semitones": 2}])
        self.assertEqual(plan1["key"], "D")
        self.assertEqual(score1["tracks"][0]["notes"][0]["pitch"], 62)
        self.assertEqual(score1["tracks"][1]["notes"][0]["pitch"], 36)
        validate_score(plan1, score1)

        plan2, score2 = apply_edits(plan1, score1, [{"type": "transpose_project", "key": "G", "direction": "down"}])
        self.assertEqual(plan2["key"], "G")
        # D -> G down is -7 semitones (62 - 7 = 55)
        self.assertEqual(score2["tracks"][0]["notes"][0]["pitch"], 55)
        self.assertEqual(score2["tracks"][1]["notes"][0]["pitch"], 36)
        validate_score(plan2, score2)

    def test_copy_insert_delete_bars(self):
        bar = 4 * PPQ
        plan = {
            "tempo": 100, "key": "C", "mode": "major", "meter": [4, 4],
            "bars": 4, "style": "pop", "tracks": ["piano"], "warnings": [],
        }
        score = {
            "ppq": PPQ, "length_ticks": 4 * bar,
            "tracks": [{
                "role": "piano", "name": "钢琴", "instrument": None, "muted": False,
                "notes": [
                    {"id": "n1", "pitch": 60, "tick": 0, "duration": 480, "velocity": 80},
                    {"id": "n2", "pitch": 64, "tick": bar, "duration": 480, "velocity": 85},
                ],
            }],
        }
        # Copy bars 1..2 to bar 5 -> auto-expands to 6 bars
        plan, score = apply_edits(plan, score, [{"type": "copy_bars", "source_bars": [1, 2], "target_bar": 5}])
        self.assertEqual(plan["bars"], 6)
        self.assertEqual(score["length_ticks"], 6 * bar)
        ticks = sorted(n["tick"] for n in score["tracks"][0]["notes"])
        self.assertEqual(ticks, [0, bar, 4 * bar, 5 * bar])
        validate_score(plan, score)

        # Insert 2 empty bars at bar 1 -> total 8 bars, all notes shifted right by 2 bars
        plan, score = apply_edits(plan, score, [{"type": "insert_bars", "at_bar": 1, "count": 2}])
        self.assertEqual(plan["bars"], 8)
        ticks = sorted(n["tick"] for n in score["tracks"][0]["notes"])
        self.assertEqual(ticks, [2 * bar, 3 * bar, 6 * bar, 7 * bar])
        validate_score(plan, score)

        # Delete bars 1..2 -> back to 6 bars, ticks shifted back
        plan, score = apply_edits(plan, score, [{"type": "delete_bars", "bars": [1, 2]}])
        self.assertEqual(plan["bars"], 6)
        ticks = sorted(n["tick"] for n in score["tracks"][0]["notes"])
        self.assertEqual(ticks, [0, bar, 4 * bar, 5 * bar])
        validate_score(plan, score)

    def test_arpeggiate_strum_humanize_articulate(self):
        bar = 4 * PPQ
        plan = {
            "tempo": 100, "key": "C", "mode": "major", "meter": [4, 4],
            "bars": 2, "style": "pop", "tracks": ["piano", "nylon_guitar"], "warnings": [],
        }
        chord_notes = [
            {"id": "c1", "pitch": 60, "tick": 0, "duration": 960, "velocity": 80},
            {"id": "c2", "pitch": 64, "tick": 0, "duration": 960, "velocity": 80},
            {"id": "c3", "pitch": 67, "tick": 0, "duration": 960, "velocity": 80},
        ]
        guitar_notes = [
            {"id": "g1", "pitch": 48, "tick": 0, "duration": 480, "velocity": 85},
            {"id": "g2", "pitch": 55, "tick": 0, "duration": 480, "velocity": 85},
            {"id": "g3", "pitch": 60, "tick": 0, "duration": 480, "velocity": 85},
            {"id": "g4", "pitch": 52, "tick": 960, "duration": 240, "velocity": 85},
        ]
        score = {
            "ppq": PPQ, "length_ticks": 2 * bar,
            "tracks": [
                {"role": "piano", "name": "钢琴", "instrument": None, "muted": False, "notes": chord_notes},
                {"role": "nylon_guitar", "name": "吉他", "instrument": None, "muted": False, "notes": guitar_notes},
            ],
        }
        # Arpeggiate piano chord (960 ticks / 240 step = 4 notes)
        plan1, score1 = apply_edits(plan, score, [
            {"type": "arpeggiate_notes", "track": "piano", "pattern": "up", "step_ticks": 240, "fill_chord": True},
        ])
        arp_notes = score1["tracks"][0]["notes"]
        self.assertEqual([n["tick"] for n in arp_notes], [0, 240, 480, 720])
        self.assertEqual([n["pitch"] for n in arp_notes], [60, 64, 67, 60])
        validate_score(plan1, score1)

        # Strum guitar chord
        plan2, score2 = apply_edits(plan, score, [
            {"type": "strum_notes", "track": "nylon_guitar", "spread_ticks": 20, "direction": "down"},
        ])
        g_chord = sorted(score2["tracks"][1]["notes"][:3], key=lambda n: n["pitch"])
        self.assertEqual([n["tick"] for n in g_chord], [0, 20, 40])
        validate_score(plan2, score2)

        # Humanize with swing + deterministic seed
        plan3, score3 = apply_edits(plan1, score1, [
            {"type": "humanize_notes", "track": "piano", "timing_ticks": 8, "velocity_range": 6, "swing": 50, "seed": 42},
        ])
        # Second note was on off-beat eighth (240), swing 50% adds +40 ticks (+/-8 jitter)
        self.assertGreater(score3["tracks"][0]["notes"][1]["tick"], 260)
        validate_score(plan3, score3)

        # Articulate legato & staccato
        plan4, score4 = apply_edits(plan, score, [
            {"type": "articulate_notes", "track": "nylon_guitar", "style": "staccato", "amount": 50},
        ])
        self.assertEqual(score4["tracks"][1]["notes"][0]["duration"], 240)
        plan5, score5 = apply_edits(plan4, score4, [
            {"type": "articulate_notes", "track": "nylon_guitar", "style": "legato", "amount": 100},
        ])
        self.assertEqual(score5["tracks"][1]["notes"][0]["duration"], 960)
        validate_score(plan5, score5)

    def test_ai_vocal_duration_bounds_across_generation_and_edit_paths(self):
        from unittest.mock import patch
        from musiccraft.local_midi import merge_infilled_score
        from musiccraft.voice import normalize_ai_vocal_notes

        # 1. Direct helper: clamps < 240 up to 240, > bar_ticks down to bar_ticks, deduplicates sub-eighth
        raw = [
            {"id": "n1", "pitch": 60, "tick": 0, "duration": 60, "velocity": 90},
            {"id": "n2", "pitch": 64, "tick": 90, "duration": 90, "velocity": 90},
            {"id": "n3", "pitch": 67, "tick": 480, "duration": 3840, "velocity": 95},
            {"id": "n4", "pitch": 69, "tick": 1860, "duration": 60, "velocity": 85},
        ]
        norm_44 = normalize_ai_vocal_notes(raw, bar_ticks=1920, length_ticks=1920, ppq=480)
        self.assertEqual([n["tick"] for n in norm_44], [0, 480, 1680])
        self.assertEqual([n["duration"] for n in norm_44], [240, 1200, 240])
        self.assertTrue(all(240 <= n["duration"] <= 1920 for n in norm_44))

        # 2. LocalMidiClient.generate_score treats vocal as melodic (not drum) and enforces [240, bar_ticks]
        client = LocalMidiClient(enabled=True, base_url="http://127.0.0.1:8010")
        captured = {}

        def fake_request(method, path, payload=None, timeout=None):
            captured["payload"] = payload
            return {
                "tracks": [
                    {"role": "piano", "notes": [{"pitch": 60, "tick": 0, "duration": 480, "velocity": 80}]},
                    {
                        "role": "vocal",
                        "notes": [
                            {"pitch": 64, "tick": 0, "duration": 80, "velocity": 90},
                            {"pitch": 65, "tick": 60, "duration": 80, "velocity": 90},
                            {"pitch": 67, "tick": 240, "duration": 2880, "velocity": 95},
                        ],
                    },
                ]
            }

        with patch.object(LocalMidiClient, "_request", side_effect=fake_request):
            score_obj = client.generate_score(MusicPlan(100, "C", "major", (3, 4), 2, "pop", ("piano", "vocal"), ()))
        vocal_spec = next(t for t in captured["payload"]["tracks"] if t["role"] == "vocal")
        self.assertFalse(vocal_spec["is_drum"])
        self.assertTrue(vocal_spec["is_vocal"])
        self.assertEqual(vocal_spec["program"], 73)
        vocal_track = next(t for t in score_obj.tracks if t.role == "vocal")
        self.assertTrue(all(240 <= n.duration <= 1440 for n in vocal_track.notes))

        # 3. merge_infilled_score enforces [240, bar_ticks] on 3/4 vocal infill while keeping outer notes
        plan_34 = {"tempo": 100, "key": "C", "mode": "major", "meter": [3, 4], "bars": 2, "style": "pop", "tracks": ["vocal"], "warnings": []}
        score_34 = {
            "ppq": 480,
            "length_ticks": 2880,
            "tracks": [{
                "role": "vocal", "name": "人声", "instrument": "vocal", "muted": False,
                "notes": [{"id": "keep-1", "pitch": 60, "tick": 0, "duration": 480, "velocity": 80, "vocal": {"lyric": "春"}}],
            }],
        }
        merged = merge_infilled_score(
            score_34,
            {"vocal": [
                {"pitch": 64, "tick": 1440, "duration": 90, "velocity": 90},
                {"pitch": 67, "tick": 1680, "duration": 3840, "velocity": 90},
            ]},
            1440,
            2880,
            bar_ticks=1440,
        )
        new_notes = [n for n in merged["tracks"][0]["notes"] if n["tick"] >= 1440]
        self.assertTrue(all(240 <= n["duration"] <= 1440 for n in new_notes))
        validate_score(plan_34, merged)

        # 4. arrange() fallback with seed_melody and insert_notes(snap=True) on vocal track
        arranged = arrange(
            MusicPlan(100, "C", "major", (3, 4), 2, "pop", ("piano", "vocal"), ()),
            seed_melody=[{"degree": 0, "tick": 0, "duration": 60}, {"degree": 2, "tick": 480, "duration": 3000}],
        )
        arr_vocal = next(t for t in arranged.tracks if t.role == "vocal")
        self.assertTrue(all(240 <= n.duration <= 1440 for n in arr_vocal.notes))

        _, edited = apply_edits(
            plan_34,
            score_34,
            [
                {"type": "insert_notes", "track": "vocal", "notes": [
                    {"id": "v-short", "pitch": 64, "tick": 480, "duration": 90, "velocity": 85},
                    {"id": "v-long", "pitch": 67, "tick": 1440, "duration": 3000, "velocity": 85},
                ]},
                {"type": "insert_notes", "track": "vocal", "snap": False, "notes": [
                    {"id": "v-exact", "pitch": 69, "tick": 960, "duration": 150, "velocity": 85},
                ]},
            ],
        )
        by_id = {n["id"]: n for n in edited["tracks"][0]["notes"]}
        self.assertEqual(by_id["v-short"]["duration"], 240)
        self.assertEqual(by_id["v-long"]["duration"], 1440)
        self.assertEqual(by_id["v-exact"]["duration"], 150)


if __name__ == "__main__":
    unittest.main()
