"""Unit tests for the vocal lyric studio (slot analysis, alignment, auto-generation, and AI assist)."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from musiccraft.lyrics import (
    align_lyric_tokens,
    analyze_vocal_lyrics,
    assist_vocal_lyric,
    generate_vocal_lyrics,
)
from musiccraft.rhyme import RhymeBook, data_dir


class VocalLyricsTests(unittest.TestCase):
    def test_analyze_vocal_lyrics_slots_rhyme_and_polyphones(self) -> None:
        notes = [
            {"id": "n1", "pitch": 60, "tick": 0, "duration": 480, "vocal": {"lyric": "春"}},
            {"id": "n2", "pitch": 64, "tick": 480, "duration": 960, "vocal": {"lyric": "长"}},
            {"id": "n3", "pitch": 67, "tick": 2000, "duration": 480, "vocal": {"lyric": "风"}},
        ]
        book = MagicMock()
        book.entries.side_effect = lambda *, char=None, rhyme_id=None: (
            [{"char": "长", "rhyme_id": "tang", "rhyme_name": "十唐", "tone": 2}]
            if char == "长"
            else ([{"char": "风", "rhyme_id": "geng", "rhyme_name": "十一庚", "tone": 1}] if char == "风" else [])
        )
        book.check.return_value = {"common_rhyme_ids": []}
        analysis = analyze_vocal_lyrics(notes, tempo=120.0, ppq=480, locked_phrases=["phrase-1"], rhyme_book=book)

        self.assertEqual(len(analysis["phrases"]), 2)
        p1, p2 = analysis["phrases"]
        self.assertTrue(p1["locked"])
        self.assertFalse(p2["locked"])
        self.assertEqual(p1["slot_count"], 2)
        self.assertFalse(p1["slots"][0]["is_long"])
        self.assertTrue(p1["slots"][1]["is_long"])
        self.assertEqual(p1["slots"][1]["contour"], "up")
        self.assertIn("chang", p1["slots"][1]["polyphones"])
        self.assertIn("zhang", p1["slots"][1]["polyphones"])
        self.assertIsNotNone(p1["rhyme_info"])
        self.assertEqual(p1["rhyme_info"]["char"], "长")
        self.assertIsNotNone(p2["rhyme_info"])
        self.assertEqual(p2["rhyme_info"]["char"], "风")

    def test_align_lyric_tokens_truncates_and_pads_long_notes(self) -> None:
        slots = [{"duration": 960}, {"duration": 480}, {"duration": 480}]
        self.assertEqual(align_lyric_tokens("春风吹又生", slots), ["春", "风", "吹"])
        self.assertEqual(align_lyric_tokens(["春", "风"], slots, auto_sustain=True), ["春", "-", "风"])
        self.assertEqual(align_lyric_tokens([], slots, fill_all=False), ["", "", ""])
        self.assertEqual(align_lyric_tokens([], slots), ["啦", "-", "-"])

    def test_generate_vocal_lyrics_respects_locked_phrases(self) -> None:
        notes = [
            {"id": "n1", "pitch": 60, "tick": 0, "duration": 480, "vocal": {"lyric": "春"}},
            {"id": "n2", "pitch": 62, "tick": 480, "duration": 480, "vocal": {"lyric": "风"}},
            {"id": "n3", "pitch": 64, "tick": 1440, "duration": 480, "vocal": {"lyric": ""}},
            {"id": "n4", "pitch": 65, "tick": 1920, "duration": 480, "vocal": {"lyric": ""}},
        ]
        analysis = analyze_vocal_lyrics(notes, tempo=120.0, ppq=480, locked_phrases=["phrase-1"])
        planner = MagicMock()
        planner.chat_json.return_value = {"phrases": [{"id": "phrase-2", "tokens": ["明", "月"]}]}

        generated = generate_vocal_lyrics(
            planner,
            analysis["phrases"],
            theme="月夜",
            locked_ids={"phrase-1"},
        )
        self.assertNotIn("phrase-1", generated)
        self.assertEqual(generated["phrase-2"], ["明", "月"])

    def test_assist_vocal_lyric_variants_rhyme_and_polish(self) -> None:
        notes = [
            {"id": "n1", "pitch": 60, "tick": 0, "duration": 480, "vocal": {"lyric": "春"}},
            {"id": "n2", "pitch": 62, "tick": 480, "duration": 480, "vocal": {"lyric": "风"}},
        ]
        book = MagicMock()
        book.entries.side_effect = lambda *, char=None, rhyme_id=None: (
            [{"char": "风", "rhyme_id": "geng", "rhyme_name": "十一庚", "tone": 1}]
            if (char == "风" or rhyme_id == "geng")
            else []
        )
        book.check.return_value = {"common_rhyme_ids": []}
        analysis = analyze_vocal_lyrics(notes, tempo=120.0, ppq=480, rhyme_book=book)
        target = analysis["phrases"][0]
        planner = MagicMock()

        planner.chat_json.return_value = {"variants": [["夜", "雨"], ["微", "光"], ["流", "星"]]}
        res_var = assist_vocal_lyric(planner, "variants", target, rhyme_book=book)
        self.assertEqual(res_var["variants"], [["夜", "雨"], ["微", "光"], ["流", "星"]])

        planner.chat_json.return_value = {"suggestions": ["夜梦", "孤灯", "远空"]}
        res_rhyme = assist_vocal_lyric(planner, "rhyme_suggest", target, rhyme_book=book)
        self.assertEqual(res_rhyme["suggestions"], ["夜梦", "孤灯", "远空"])
        self.assertTrue(res_rhyme["rhyme_name"])

        planner.chat_json.return_value = {"tokens": ["轻", "风"]}
        res_polish = assist_vocal_lyric(planner, "polish", target, rhyme_book=book)
        self.assertEqual(res_polish["tokens"], ["轻", "风"])

    def test_fill_all_flattens_multichar_and_leaves_no_empty_slots(self) -> None:
        slots = [{"duration": 480}, {"duration": 480}, {"duration": 480}, {"duration": 480}]
        # Multi-character Chinese string inside list gets split into characters
        self.assertEqual(align_lyric_tokens(["晨风拂过"], slots, auto_sustain=False), ["晨", "风", "拂", "过"])
        # Short input with auto_sustain=False still fills every slot (no "")
        self.assertEqual(align_lyric_tokens(["春", "风"], slots, auto_sustain=False), ["春", "风", "-", "-"])
        # Completely empty input still fills every slot by default
        filled_empty = align_lyric_tokens([], slots, auto_sustain=True)
        self.assertEqual(len(filled_empty), 4)
        self.assertTrue(all(tok for tok in filled_empty))

        # generate_vocal_lyrics recovers from mismatched IDs / text keys without blank slots
        notes = [
            {"id": "n1", "pitch": 60, "tick": 0, "duration": 480},
            {"id": "n2", "pitch": 62, "tick": 480, "duration": 480},
            {"id": "n3", "pitch": 64, "tick": 3000, "duration": 480},
            {"id": "n4", "pitch": 65, "tick": 3480, "duration": 480},
        ]
        analysis = analyze_vocal_lyrics(notes, tempo=120.0, ppq=480)
        planner = MagicMock()
        planner.chat_json.return_value = {
            "phrases": [
                {"id": "1", "text": "晨风"},
                {"id": "phrase_2", "tokens": ["山岗"]},
            ]
        }
        generated = generate_vocal_lyrics(planner, analysis["phrases"], auto_sustain=False)
        self.assertEqual(generated["phrase-1"], ["晨", "风"])
        self.assertEqual(generated["phrase-2"], ["山", "岗"])

    def test_strips_leading_sustain_markers_before_first_lyric(self) -> None:
        slots = [{"duration": 960}, {"duration": 960}, {"duration": 480}, {"duration": 480}, {"duration": 480}]
        aligned = align_lyric_tokens(["-", "-", "山", "风", "轻"], slots, auto_sustain=True)
        self.assertEqual(aligned[0], "山")
        self.assertNotEqual(aligned[0], "-")
        self.assertEqual(len(aligned), 5)
        self.assertTrue(all(tok for tok in aligned))

        only_dashes = align_lyric_tokens(["-", "-", "-"], slots[:3], auto_sustain=True)
        self.assertEqual(only_dashes[0], "啦")


if __name__ == "__main__":
    unittest.main()
