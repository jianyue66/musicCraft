import unittest

from musiccraft.editing import EditError, apply_edits


def _sample_score():
    plan = {
        "tempo": 120,
        "key": "C",
        "mode": "major",
        "meter": [4, 4],
        "bars": 4,
        "style": "pop",
        "tracks": ["piano", "violin"],
        "warnings": [],
    }
    score = {
        "ppq": 480,
        "length_ticks": 4 * 1920,
        "tracks": [
            {
                "role": "piano",
                "name": "钢琴",
                "instrument": None,
                "muted": False,
                "notes": [
                    {"id": "p1", "pitch": 60, "tick": 120, "duration": 480, "velocity": 80},
                    {"id": "p2", "pitch": 64, "tick": 1920, "duration": 480, "velocity": 60},
                    {"id": "p3", "pitch": 72, "tick": 3840, "duration": 480, "velocity": 90},
                ],
            },
            {
                "role": "violin",
                "name": "小提琴",
                "instrument": None,
                "muted": False,
                "notes": [],
            },
        ],
    }
    return plan, score


class EditingOperationsTests(unittest.TestCase):
    def test_insert_update_quantize_scale_and_delete(self):
        plan, score = _sample_score()
        _, updated = apply_edits(
            plan,
            score,
            [
                {"type": "insert_notes", "track": "piano", "snap": False, "notes": [
                    {"id": "p4", "pitch": 67, "tick": 240, "duration": 200, "velocity": 70},
                ]},
                {"type": "insert_notes", "track": "piano", "snap": True, "notes": [
                    {"id": "p5", "pitch": 69, "tick": 110, "duration": 240, "velocity": 75},
                ]},
                {"type": "update_note", "track": "piano", "note_id": "p1", "changes": {"pitch": 62}},
                {"type": "quantize_notes", "track": "piano", "note_ids": ["p1", "p4"], "grid_ticks": 240},
                {"type": "scale_durations", "track": "piano", "note_ids": ["p4"], "percent": 50},
                {"type": "delete_notes", "track": "piano", "note_ids": ["p3"]},
            ],
        )
        notes = {n["id"]: n for n in updated["tracks"][0]["notes"]}
        self.assertNotIn("p3", notes)
        self.assertEqual(notes["p1"]["pitch"], 62)
        self.assertEqual(notes["p1"]["tick"], 240)  # 120 rounds forward at grid 240
        self.assertEqual(notes["p4"]["duration"], 100)
        self.assertEqual(notes["p5"]["tick"], 0)  # 110 snaps to 0 (eighth grid 240)

    def test_transpose_move_velocity_duplicate_and_selections(self):
        plan, score = _sample_score()
        _, updated = apply_edits(
            plan,
            score,
            [
                {"type": "transpose_notes", "track": "piano", "selection": {"bars": [2, 3], "pitch": [60, 68]}, "semitones": 2},
                {"type": "move_notes", "track": "piano", "selection": {"ticks": [0, 480]}, "offset_ticks": 240},
                {"type": "change_velocity", "track": "piano", "selection": {"all": True}, "ramp": [50, 100]},
                {"type": "duplicate_notes", "track": "piano", "note_ids": ["p1", "p2"], "offset_ticks": 480, "target_track": "violin"},
            ],
        )
        piano = {n["id"]: n for n in updated["tracks"][0]["notes"]}
        violin = updated["tracks"][1]["notes"]
        self.assertEqual(piano["p1"]["tick"], 360)
        self.assertEqual(piano["p2"]["pitch"], 66)  # transposed (bar 2, pitch 64)
        self.assertEqual(piano["p3"]["pitch"], 72)  # outside pitch filter [60, 68]
        self.assertEqual([piano["p1"]["velocity"], piano["p2"]["velocity"], piano["p3"]["velocity"]], [50, 72, 100])
        self.assertEqual(len(violin), 2)
        self.assertEqual(violin[0]["tick"], 840)

    def test_selection_and_compose_span_guards(self):
        plan, score = _sample_score()
        plan["bars"] = 24
        score["length_ticks"] = 24 * 1920

        with self.assertRaises(EditError):
            apply_edits(plan, score, [{"type": "duplicate_notes", "track": "piano", "note_ids": ["p1"], "offset_ticks": 0}])

        with self.assertRaises(EditError):
            apply_edits(plan, score, [{"type": "delete_notes", "track": "piano", "selection": {"bars": [1, 2], "ticks": [0, 480]}}])

        with self.assertRaises(EditError):
            apply_edits(plan, score, [{"type": "delete_notes", "track": "piano", "selection": {"bars": [2, 2], "pitch": [10, 20]}}])

        class DummyComposer:
            def compose_section(self, *args, **kwargs):
                raise AssertionError("should fail span check before invoking composer")

        with self.assertRaisesRegex(EditError, "16 小节"):
            apply_edits(
                plan,
                score,
                [{"type": "compose_section", "tracks": ["piano"], "bars": [1, 20]}],
                composer=DummyComposer(),
            )

    def test_vocal_editing_update_insert_and_set_vocal(self):
        plan, score = _sample_score()
        plan["tracks"] = ["piano", "track-1"]
        score["tracks"][1] = {
            "role": "track-1",
            "name": "人声",
            "instrument": "vocal",
            "muted": False,
            "voice_bank": None,
            "root_pitch": 60,
            "notes": [
                {"id": "v1", "pitch": 60, "tick": 0, "duration": 480, "velocity": 80},
                {"id": "v2", "pitch": 62, "tick": 480, "duration": 480, "velocity": 80},
                {"id": "v3", "pitch": 64, "tick": 960, "duration": 480, "velocity": 80},
                {"id": "v4", "pitch": 65, "tick": 1440, "duration": 480, "velocity": 80},
            ],
        }

        _, updated = apply_edits(
            plan,
            score,
            [
                {"type": "update_note", "track": "track-1", "note_id": "v1", "changes": {"vocal": {"lyric": "春", "cents": 25}}},
                {"type": "update_note", "track": "track-1", "note_id": "v1", "changes": {"vocal": None}},
                {"type": "insert_notes", "track": "track-1", "notes": [
                    {"id": "v5", "pitch": 67, "tick": 1920, "duration": 480, "velocity": 85,
                     "vocal": {"lyric": "花", "vibrato_depth": 40, "vibrato_rate": 5.5}},
                ]},
                {"type": "set_vocal", "track": "track-1", "selection": {"bars": [1, 1]},
                 "lyrics": ["春", "-", "风", "来"], "vocal": {"vibrato_depth": 50, "vibrato_rate": 5.0}},
            ],
        )
        v_notes = {n["id"]: n for n in updated["tracks"][1]["notes"]}
        self.assertEqual(v_notes["v1"]["vocal"]["lyric"], "春")
        self.assertTrue(v_notes["v1"]["vocal"]["pinyin"])
        self.assertEqual(v_notes["v1"]["vocal"]["vibrato_depth"], 50)
        self.assertNotIn("lyric", v_notes["v2"]["vocal"])
        self.assertEqual(v_notes["v2"]["vocal"]["vibrato_depth"], 50)
        self.assertEqual(v_notes["v3"]["vocal"]["lyric"], "风")
        self.assertEqual(v_notes["v4"]["vocal"]["lyric"], "来")
        self.assertEqual(v_notes["v5"]["vocal"]["vibrato_depth"], 40)

        with self.assertRaises(EditError):
            apply_edits(plan, score, [{"type": "set_vocal", "track": "piano", "selection": {"all": True}, "lyrics": ["a"]}])
        with self.assertRaises(EditError):
            apply_edits(plan, score, [{"type": "update_note", "track": "piano", "note_id": "p1", "changes": {"vocal": {"lyric": "a"}}}])
