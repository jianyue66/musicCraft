import importlib.util
import json
import sys
import threading
import types
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def _load_midi_worker():
    """Import services/midi_worker/server.py using lightweight stubs if torch/midigpt aren't in .venv."""
    name = "midi_worker_under_test"
    if name in sys.modules:
        return sys.modules[name]

    added: list[str] = []
    for mod in ("torch", "midigpt", "midigpt.inference"):
        if mod in sys.modules:
            continue
        module = types.ModuleType(mod)
        if mod == "torch":
            module.cuda = types.SimpleNamespace(
                is_available=lambda: False,
                memory_allocated=lambda: 0,
                memory_reserved=lambda: 0,
                get_device_properties=lambda idx: types.SimpleNamespace(total_memory=0),
                empty_cache=lambda: None,
                ipc_collect=lambda: None,
            )
        elif mod == "midigpt":
            class _Stub:
                def __init__(self, **kwargs):
                    for k, v in kwargs.items():
                        setattr(self, k, v)
            module.Bar = _Stub
            module.Note = _Stub
            module.Score = _Stub
            module.Track = _Stub
        elif mod == "midigpt.inference":
            class _ReqErr(Exception):
                pass
            class _Stub:
                def __init__(self, **kwargs):
                    for k, v in kwargs.items():
                        setattr(self, k, v)
            module.GenerationRequest = _Stub
            module.InferenceConfig = _Stub
            module.InferenceEngine = object
            module.RequestValidationError = _ReqErr
            module.TrackPrompt = _Stub
        sys.modules[mod] = module
        added.append(mod)

    try:
        path = Path(__file__).resolve().parents[1] / "services" / "midi_worker" / "server.py"
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        for mod in added:
            sys.modules.pop(mod, None)


mw = _load_midi_worker()


class _FakeGenreGrouping:
    def num_genres(self):
        return 2

    def decode(self, idx):
        return ("pop", "rock")[idx]


class _FakeVocabConfig:
    def to_json(self):
        return json.dumps({
            "num_bars_map": [4, 8],
            "time_signatures": ["3/4", "4/4", "6/8"],
            "token_domains": [{"type": "TimeAbsolutePos"}, {"type": "NoteOnset"}],
        })

    genre_grouping = _FakeGenreGrouping()


class _FakeAnalyzer:
    def attribute_sizes(self):
        return {"key_signature": 25, "bar_note_density": 10, "bar_max_polyphony": 10, "silence_proportion": 10}

    def attribute_levels(self):
        return {"key_signature": "track", "bar_note_density": "bar", "bar_max_polyphony": "bar", "silence_proportion": "track"}

    def attribute_track_types(self):
        return {"key_signature": "melodic", "bar_note_density": "drum", "bar_max_polyphony": "melodic", "silence_proportion": "both"}


class _FakeEngine:
    def __init__(self):
        self._tokenizer = types.SimpleNamespace(_vocab=types.SimpleNamespace(config=lambda: _FakeVocabConfig()))
        self._analyzer = _FakeAnalyzer()
        self.requests = []

    def session(self, score, req):
        self.requests.append((score, req))

        class _Runner:
            def run(inner):
                return inner

            def resample(inner, ppq):
                # Echo each bar back with 1 synthesized note per track bar in 480 PPQ
                NoteCls = mw.Note
                TrackCls = mw.Track
                BarCls = mw.Bar
                out_tracks = []
                for tr in score.tracks:
                    bars = [
                        BarCls(
                            notes=[NoteCls(pitch=36 if tr.track_type == "drum" else 62, velocity=90, onset_ticks=0, duration_ticks=480)],
                            ts_numerator=4,
                            ts_denominator=4,
                            beat_length=4.0,
                        )
                        for _ in tr.bars
                    ]
                    out_tracks.append(TrackCls(bars=bars, instrument=tr.instrument, track_type=tr.track_type))
                return mw.Score(tracks=out_tracks, resolution=ppq, tempo=score.tempo)

        return _Runner()


class MidiWorkerTests(unittest.TestCase):
    def test_key_genre_and_density_helpers(self):
        self.assertEqual(mw.musiccraft_key_to_id("C", "major"), 0)
        self.assertEqual(mw.musiccraft_key_to_id("Eb", "minor"), 15)
        self.assertEqual(mw.musiccraft_key_to_id("H", "major"), 24)
        self.assertEqual(mw.musiccraft_key_to_id("C", "dorian"), 24)
        self.assertEqual(mw.map_style_to_genre("lofi", ["pop", "jazz"]), "jazz")
        self.assertIsNone(mw.map_style_to_genre("rock", ["pop"]))

        caps = mw.ModelCapabilities(
            model_dim_options=[4, 8],
            supported_meters=[[4, 4]],
            genres=["pop"],
            attr_sizes={"bar_note_density": 10, "bar_max_polyphony": 10, "silence_proportion": 10},
            attr_levels={"bar_note_density": "bar", "bar_max_polyphony": "bar", "silence_proportion": "track"},
            attr_track_types={"bar_note_density": "drum", "bar_max_polyphony": "melodic", "silence_proportion": "both"},
            controls={},
        )
        t_attrs, b_attrs = mw._density_attributes(caps, is_drum=True, density="high", target_bars=[0, 1])
        self.assertIn("silence_proportion", t_attrs)
        self.assertIn("bar_note_density", b_attrs[0])
        self.assertNotIn("bar_max_polyphony", b_attrs[0])

        v_t_attrs, v_b_attrs = mw._density_attributes(caps, is_drum=False, density="auto", target_bars=[0], is_vocal=True)
        self.assertEqual(v_b_attrs[0]["bar_max_polyphony"], 0)
        self.assertEqual(v_t_attrs["silence_proportion"], 2)

        low_t_attrs, _ = mw._density_attributes(caps, is_drum=False, density="low", target_bars=[0], is_vocal=False)
        self.assertLess(low_t_attrs["silence_proportion"], 5)

    def test_worker_http_origin_guard_endpoints_and_busy_lock(self):
        state = mw.WorkerState("prism_medium", "cpu", 0.0)
        engine = _FakeEngine()
        state.engine = engine
        state.capabilities = mw.ModelCapabilities(
            model_dim_options=[4, 8],
            supported_meters=[[4, 4], [3, 4], [6, 8]],
            genres=["pop", "rock"],
            attr_sizes=_FakeAnalyzer().attribute_sizes(),
            attr_levels=_FakeAnalyzer().attribute_levels(),
            attr_track_types=_FakeAnalyzer().attribute_track_types(),
            controls={"density": True, "genre": True, "key_signature": True, "temperature": True, "remix": True},
        )
        server = mw.WorkerServer(("127.0.0.1", 0), state)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"

        # Reject cross-origin browser requests (GPU DoS guard)
        evil_req = Request(
            f"{base}/generate",
            method="POST",
            headers={"Origin": "https://evil.example", "Content-Type": "text/plain"},
            data=b"{}",
        )
        with self.assertRaises(HTTPError) as err:
            urlopen(evil_req, timeout=2)
        self.assertEqual(err.exception.code, 403)

        # Reject untrusted Host
        bad_host = Request(f"{base}/health", headers={"Host": "evil.example:8010"})
        with self.assertRaises(HTTPError) as err2:
            urlopen(bad_host, timeout=2)
        self.assertEqual(err2.exception.code, 403)

        # Valid /generate
        gen_payload = {
            "plan": {"tempo": 100, "key": "C", "mode": "major", "meter": [4, 4], "bars": 2, "style": "pop"},
            "tracks": [{"role": "piano", "program": 0, "is_drum": False}, {"role": "drums", "program": 0, "is_drum": True}],
            "options": {"density": "medium", "temperature": 1.0},
        }
        with urlopen(Request(f"{base}/generate", data=json.dumps(gen_payload).encode()), timeout=2) as res:
            gen_data = json.load(res)
        self.assertEqual(len(gen_data["tracks"]), 2)
        self.assertEqual(len(gen_data["tracks"][0]["notes"]), 2)

        # Valid /infill including bars=6, span=5 fallback window dim=8
        compose_payload = {
            "mode": "infill",
            "plan": {"tempo": 100, "key": "C", "mode": "major", "meter": [4, 4], "bars": 6, "style": "pop"},
            "target_bars": [0, 1, 2, 3, 4],
            "tracks": [
                {"role": "piano", "program": 0, "is_drum": False, "target": True, "ignore": False, "notes": []},
            ],
            "options": {"remix": {"amount": 0.5, "mode": "pitch"}},
        }
        with urlopen(Request(f"{base}/infill", data=json.dumps(compose_payload).encode()), timeout=2) as res:
            infill_data = json.load(res)
        self.assertEqual(infill_data["target_bars"], [0, 1, 2, 3, 4])
        self.assertEqual(engine.requests[-1][1].config.model_dim, 8)

        # Valid extend_ar
        ext_payload = {
            "mode": "extend_ar",
            "old_bars": 2,
            "plan": {"tempo": 100, "key": "C", "mode": "major", "meter": [4, 4], "bars": 4, "style": "pop"},
            "target_bars": [2, 3],
            "tracks": [{"role": "piano", "program": 0, "is_drum": False, "target": True, "ignore": False, "notes": []}],
        }
        with urlopen(Request(f"{base}/compose", data=json.dumps(ext_payload).encode()), timeout=2) as res:
            ext_data = json.load(res)
        self.assertEqual(ext_data["target_bars"], [2, 3])
        self.assertTrue(all(n["tick"] >= 2 * 1920 for n in ext_data["tracks"][0]["notes"]))

        # Vocal track bounds in /generate: duration clamped to [PPQ // 2, bar_ticks]
        class _VocalExtEngine(_FakeEngine):
            def session(self, score, req):
                runner = super().session(score, req)
                orig_resample = runner.resample

                def resample_short_long(ppq):
                    res_score = orig_resample(ppq)
                    res_score.tracks[0].bars[0].notes = [
                        mw.Note(pitch=64, velocity=90, onset_ticks=0, duration_ticks=60),
                        mw.Note(pitch=67, velocity=90, onset_ticks=480, duration_ticks=3840),
                    ]
                    return res_score

                runner.resample = resample_short_long
                return runner

        state.engine = _VocalExtEngine()
        v_payload = {
            "plan": {"tempo": 100, "key": "C", "mode": "major", "meter": [3, 4], "bars": 2, "style": "pop"},
            "tracks": [{"role": "vocal", "program": 73, "is_drum": False, "is_vocal": True}],
        }
        with urlopen(Request(f"{base}/generate", data=json.dumps(v_payload).encode()), timeout=2) as res:
            v_data = json.load(res)
        v_notes = v_data["tracks"][0]["notes"]
        self.assertEqual(v_notes[0]["duration"], 240)
        self.assertEqual(v_notes[1]["duration"], 1440)
        state.engine = engine

        # Lock held -> 429 busy
        state.infer_lock.acquire()
        try:
            with self.assertRaises(HTTPError) as busy_err:
                urlopen(Request(f"{base}/generate", data=json.dumps(gen_payload).encode()), timeout=2)
            self.assertEqual(busy_err.exception.code, 429)
        finally:
            state.infer_lock.release()
