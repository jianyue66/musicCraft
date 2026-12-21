"""Unit tests for OpenUtau DiffSinger ONNX voice bank parsing, phrase compilation, and caching."""

from __future__ import annotations

import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from musiccraft.local_voice import VoiceWorkerManager, build_vocal_phrase_plan
from musiccraft.vocal_compile import (
    VOCAL_RENDER_VERSION,
    compile_phrase_f0,
    compile_phrase_phonemes,
    compile_phrase_words,
    segment_vocal_phrases,
)
from musiccraft.voice import VoiceLibrary


class DiffSingerVoiceTests(unittest.TestCase):
    def test_parse_and_import_diffsinger_zip(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "dsconfig.yaml",
                "acoustic: acoustic.onnx\nvocoder: vocoder.onnx\nsample_rate: 44100\nhop_size: 512\nphonemes:\n  - SP\n  - ch\n  - un\n  - a\n",
            )
            zf.writestr("dsdict.yaml", "entries:\n  chun: [ch, un]\n")
            zf.writestr("acoustic.onnx", b"dummy_onnx_acoustic")
            zf.writestr("vocoder.onnx", b"dummy_onnx_vocoder")
        raw = buf.getvalue()

        with tempfile.TemporaryDirectory() as tmp:
            lib = VoiceLibrary(Path(tmp))
            bank_id = lib.import_bank(io.BytesIO(raw), len(raw), "测试 AI 声库", zipped=True)
            manifest = lib.manifest(bank_id)
            self.assertIsNotNone(manifest)
            assert manifest is not None
            self.assertEqual(manifest["engine"], "diffsinger")
            self.assertEqual(manifest["acoustic"], "acoustic.onnx")
            self.assertEqual(manifest["vocoder"], "vocoder.onnx")
            self.assertEqual(manifest["phonemes"], ["SP", "ch", "un", "a"])

            listed = lib.list()
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["engine"], "diffsinger")
            self.assertEqual(listed[0]["count"], 4)

    def test_segment_vocal_phrases_splits_on_rest_and_hashes_deterministically(self) -> None:
        notes = [
            {"id": "v1", "pitch": 60, "tick": 0, "duration": 480, "velocity": 100, "vocal": {"lyric": "春"}},
            {"id": "v2", "pitch": 62, "tick": 480, "duration": 480, "velocity": 100, "vocal": {"lyric": "风"}},
            {"id": "v3", "pitch": 64, "tick": 1440, "duration": 480, "velocity": 100, "vocal": {"lyric": "吹"}},
        ]
        phrases_a = segment_vocal_phrases(notes, tempo=120.0, ppq=480, voice_bank="bank1")
        self.assertEqual(len(phrases_a), 2)
        self.assertEqual(phrases_a[0]["text_preview"], "春风")
        self.assertEqual(phrases_a[1]["text_preview"], "吹")

        notes_modified = [dict(notes[0]), {**notes[1], "vocal": {"lyric": "雨"}}, dict(notes[2])]
        phrases_b = segment_vocal_phrases(notes_modified, tempo=120.0, ppq=480, voice_bank="bank1")
        self.assertNotEqual(phrases_a[0]["hash"], phrases_b[0]["hash"])
        self.assertEqual(phrases_a[1]["hash"], phrases_b[1]["hash"])

    def test_compile_phrase_phonemes_handles_cjk_and_sustain(self) -> None:
        notes = [
            {"pitch": 60, "tick": 0, "duration": 480, "vocal": {"lyric": "春", "pinyin": ""}},
            {"pitch": 62, "tick": 720, "duration": 480, "vocal": {"lyric": "-", "pinyin": ""}},
        ]
        compiled = compile_phrase_phonemes(notes)
        self.assertEqual([seg["phoneme"] for seg in compiled], ["ch", "un", "SP", "un"])
        self.assertFalse(compiled[0]["is_rest"])
        self.assertTrue(compiled[2]["is_rest"])
        self.assertEqual(compiled[2]["duration_ticks"], 240)

    def test_compile_phrase_f0_applies_tuning_envelope(self) -> None:
        envelope = [0] * 65
        envelope[32] = 100
        notes = [
            {
                "pitch": 69,
                "tick": 0,
                "duration": 960,
                "vocal": {"cents": 100, "pitch_envelope": envelope},
            }
        ]
        f0 = compile_phrase_f0(notes, 0, 960, tempo=120.0, ppq=480, sample_rate=44100, hop_size=512)
        self.assertGreater(len(f0), 10)
        # At cents=+100, A4 (440Hz) rises to ~466.164Hz; midpoint adds another +100 cents (~493.883Hz).
        self.assertGreater(f0[0], 460.0)
        self.assertGreater(f0[len(f0) // 2], f0[0])

    def test_build_vocal_phrase_plan_reports_cached_status(self) -> None:
        notes = [{"id": "v1", "pitch": 60, "tick": 0, "duration": 480, "velocity": 100, "vocal": {"lyric": "明"}}]
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            plan_miss = build_vocal_phrase_plan(
                notes, tempo=120.0, ppq=480, voice_bank="bank1", root_pitch=60, cache_dir=cache_dir
            )
            self.assertEqual(len(plan_miss), 1)
            self.assertFalse(plan_miss[0]["cached"])
            self.assertIsNone(plan_miss[0]["audio_url"])

            wav_file = cache_dir / f"{plan_miss[0]['hash']}.wav"
            wav_file.write_bytes(b"RIFF" + b"\x00" * 60)

            plan_hit = build_vocal_phrase_plan(
                notes, tempo=120.0, ppq=480, voice_bank="bank1", root_pitch=60, cache_dir=cache_dir
            )
            self.assertTrue(plan_hit[0]["cached"])
            self.assertEqual(plan_hit[0]["audio_url"], f"/api/vocal-cache/{plan_miss[0]['hash']}.wav")

    def test_voice_worker_manager_disabled_and_missing(self) -> None:
        disabled = VoiceWorkerManager(enabled=False)
        self.assertEqual(disabled.start(), "disabled")
        missing = VoiceWorkerManager(enabled=True, base_url="http://127.0.0.1:59997", python_path=Path("/nonexistent/python"))
        self.assertEqual(missing.start(wait_seconds=0.1), "missing")

    def test_parse_diffsinger_submodels_dsdicts_and_missing_embeds(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "Bank/dsconfig.yaml",
                "acoustic: files/acoustic.onnx\nvocoder: dsvocoder/vocoder.onnx\nphonemes: files/phonemes.json\nspeakers:\n  - embeds/spk1\n",
            )
            zf.writestr("Bank/files/acoustic.onnx", b"ac")
            zf.writestr("Bank/dsvocoder/vocoder.onnx", b"voc")
            zf.writestr("Bank/files/phonemes.json", '{"SP": 2, "zh/a": 3}')
            zf.writestr("Bank/dsdur/dsdict-ar.yaml", "entries: []\n")
            zf.writestr("Bank/dsdur/dsdict-zh.yaml", "entries:\n  - {grapheme: chen, phonemes: [zh/a]}\n")
            zf.writestr("Bank/dsdur/dsconfig.yaml", "linguistic: ../files/ld.onnx\ndur: ../files/dur.onnx\n")
            zf.writestr("Bank/dspitch/dsconfig.yaml", "linguistic: ../files/lp.onnx\npitch: ../files/pitch.onnx\n")
            zf.writestr("Bank/dsvariance/dsconfig.yaml", "linguistic: ../files/lv.onnx\nvariance: ../files/var.onnx\nphonemes: ../files/pv.json\n")
            for f in ("ld.onnx", "dur.onnx", "lp.onnx", "pitch.onnx", "lv.onnx", "var.onnx"):
                zf.writestr(f"Bank/files/{f}", b"m")
            zf.writestr("Bank/files/pv.json", '{"SP": 2, "zh/a": 3}')
        raw = buf.getvalue()

        with tempfile.TemporaryDirectory() as tmp:
            lib = VoiceLibrary(Path(tmp))
            bank_id = lib.import_bank(io.BytesIO(raw), len(raw), "Submodel Bank", zipped=True)
            manifest = lib.manifest(bank_id)
            assert manifest is not None
            self.assertEqual(manifest["dict_path"], "Bank/dsdur/dsdict-zh.yaml")
            self.assertEqual(manifest["dsdicts"]["zh"], "Bank/dsdur/dsdict-zh.yaml")
            self.assertEqual(manifest["linguistic_dur"], "Bank/files/ld.onnx")
            self.assertEqual(manifest["dur_model"], "Bank/files/dur.onnx")
            self.assertEqual(manifest["linguistic_pitch"], "Bank/files/lp.onnx")
            self.assertEqual(manifest["pitch_model"], "Bank/files/pitch.onnx")
            self.assertEqual(manifest["linguistic_variance"], "Bank/files/lv.onnx")
            self.assertEqual(manifest["variance_model"], "Bank/files/var.onnx")
            self.assertTrue(manifest["missing_speaker_embeds"])
            self.assertTrue(lib.list()[0]["missing_speaker_embeds"])

    def test_compile_phrase_words_and_render_version_hash(self) -> None:
        notes = [
            {"id": "1", "pitch": 60, "tick": 0, "duration": 240, "vocal": {"lyric": "晨"}},
            {"id": "2", "pitch": 62, "tick": 480, "duration": 240, "vocal": {"lyric": "-"}},
            {"id": "3", "pitch": 64, "tick": 720, "duration": 240, "vocal": {"lyric": "あ"}},
            {"id": "4", "pitch": 65, "tick": 960, "duration": 240, "vocal": {"lyric": "la"}},
        ]
        words = compile_phrase_words(notes)
        self.assertEqual([(w["syllable"], w["lang"], w["is_rest"], w["is_sustain"]) for w in words], [
            ("chen", "zh", False, False),
            ("SP", "rest", True, False),
            ("-", "zh", False, True),
            ("あ", "ja", False, False),
            ("la", "en", False, False),
        ])
        self.assertGreaterEqual(VOCAL_RENDER_VERSION, 3)

    def test_legato_micro_gap_absorption(self) -> None:
        notes = [
            {"id": "1", "pitch": 48, "tick": 0, "duration": 210, "vocal": {"lyric": "晨"}},
            {"id": "2", "pitch": 52, "tick": 240, "duration": 210, "vocal": {"lyric": "风"}},
            {"id": "3", "pitch": 55, "tick": 480, "duration": 210, "vocal": {"lyric": "-"}},
        ]
        words = compile_phrase_words(notes)
        self.assertFalse(any(w["is_rest"] for w in words))
        self.assertEqual([w["duration_ticks"] for w in words], [240, 240, 210])
        self.assertTrue(words[-1]["is_sustain"])

    def test_parse_diffsinger_txt_dicts_and_vocoder_yaml(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("Bank/dsconfig.yaml", "acoustic: files/acoustic.onnx\nvocoder: dsvocoder\nphonemes: files/phonemes.json\n")
            zf.writestr("Bank/files/acoustic.onnx", b"ac")
            zf.writestr("Bank/dsvocoder/vocoder.onnx", b"voc")
            zf.writestr("Bank/dsvocoder/vocoder.yaml", "sample_rate: 24000\nhop_size: 256\n")
            zf.writestr("Bank/files/phonemes.json", '{"SP": 0, "ch": 1, "en": 2}')
            zf.writestr("Bank/files/dictionary-zh.txt", "chen\tch en\n")
        raw = buf.getvalue()

        with tempfile.TemporaryDirectory() as tmp:
            lib = VoiceLibrary(Path(tmp))
            bank_id = lib.import_bank(io.BytesIO(raw), len(raw), "TxtDict Bank", zipped=True)
            manifest = lib.manifest(bank_id)
            assert manifest is not None
            self.assertEqual(manifest["sample_rate"], 24000)
            self.assertEqual(manifest["hop_size"], 256)
            self.assertEqual(manifest["txt_dicts"]["zh"], "Bank/files/dictionary-zh.txt")
            self.assertEqual(manifest["zh_dict_path"], "Bank/files/dictionary-zh.txt")

    def test_vocal_render_version_and_deterministic_phrase_hash(self) -> None:
        from musiccraft.vocal_compile import VOCAL_RENDER_VERSION

        self.assertGreaterEqual(VOCAL_RENDER_VERSION, 10)
        notes = [
            {"id": "1", "pitch": 60, "tick": 0, "duration": 240, "velocity": 90, "vocal": {"lyric": "晨", "pinyin": "chen"}},
            {"id": "2", "pitch": 62, "tick": 240, "duration": 240, "velocity": 90, "vocal": {"lyric": "风", "pinyin": "feng"}},
        ]
        ph1 = segment_vocal_phrases(notes, 90.0, 480, voice_bank="ds1")[0]
        ph2 = segment_vocal_phrases(notes, 90.0, 480, voice_bank="ds1")[0]
        self.assertEqual(ph1["hash"], ph2["hash"])


if __name__ == "__main__":
    unittest.main()
