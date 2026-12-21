import json
import threading
import unittest
from dataclasses import asdict
from io import BytesIO
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from mido import Message, MidiFile, MidiTrack

from musiccraft.editing import apply_edits, validate_plan, validate_score
from musiccraft.instruments import (
    INSTRUMENT_CATALOG,
    INSTRUMENT_CATEGORIES,
    INSTRUMENT_MAP,
    LEGACY_ROLE_ORDER,
    grouped_role_prompt_map,
    match_gm_program,
)
from musiccraft.local_midi import LocalMidiClient, _track_instrument_spec
from musiccraft.midi import DRUM_CHANNEL, INSTRUMENTS, arrange, encode_midi
from musiccraft.midi_import import decode_midi
from musiccraft.planner import TRACK_ROLES, MusicPlan
from musiccraft.projects import ProjectStore
from musiccraft.remote_planner import PLAN_OPTIONS, RemotePlanner, _validate_response
from musiccraft.server import WorkbenchServer


class InstrumentCatalogTests(unittest.TestCase):
    def test_catalog_integrity_and_legacy_compatibility(self):
        self.assertEqual(len(INSTRUMENT_CATEGORIES), 10)
        self.assertEqual(len(INSTRUMENT_CATALOG), 64)
        ids = [spec.id for spec in INSTRUMENT_CATALOG]
        self.assertEqual(len(ids), len(set(ids)))

        for legacy_id in LEGACY_ROLE_ORDER:
            self.assertIn(legacy_id, INSTRUMENT_MAP)
            self.assertIn(legacy_id, TRACK_ROLES)
            self.assertIn(legacy_id, INSTRUMENTS)

        self.assertIn("vocal", INSTRUMENT_MAP)
        self.assertNotIn("vocal", TRACK_ROLES)

        used_pref_channels = []
        for spec in INSTRUMENT_CATALOG:
            if spec.is_drum or spec.is_vocal:
                self.assertIsNone(spec.gm_program)
            else:
                self.assertIsInstance(spec.gm_program, int)
                self.assertTrue(0 <= spec.gm_program <= 127)
            if spec.preferred_channel is not None:
                used_pref_channels.append(spec.preferred_channel)
        self.assertEqual(len(used_pref_channels), len(set(used_pref_channels)))

    def test_arrange_and_validate_all_arrange_roles(self):
        tracks = (
            "distortion_guitar",
            "organ",
            "guzheng",
            "french_horn",
            "tubular_bells",
            "synth_bass",
            "trumpet",
            "piccolo",
            "erhu",
            "marimba",
            "drums",
        )
        plan = MusicPlan(100, "D", "minor", (4, 4), 2, "rock", tracks, ())
        score = arrange(plan)
        plan_dict = {**asdict(plan), "meter": list(plan.meter), "tracks": list(plan.tracks), "warnings": []}
        score_dict = asdict(score)

        validate_plan(plan_dict)
        validate_score(plan_dict, score_dict)
        for track in score.tracks:
            self.assertGreater(len(track.notes), 0, f"{track.role} should generate notes")

    def test_encode_midi_assigns_unique_channels_for_15_new_tracks_plus_drums(self):
        new_pitched = tuple(
            spec.id
            for spec in INSTRUMENT_CATALOG
            if not spec.is_drum and not spec.is_vocal and spec.preferred_channel is None
        )[:15]
        self.assertEqual(len(new_pitched), 15)
        tracks = new_pitched + ("drums",)
        plan = MusicPlan(110, "C", "major", (4, 4), 1, "pop", tracks, ())
        score = arrange(plan)
        raw_midi = encode_midi(plan, score)

        midi = MidiFile(file=BytesIO(raw_midi))
        channels_by_prog = {}
        drum_channels = set()
        for midi_track in midi.tracks[1:]:
            for msg in midi_track:
                if msg.type == "program_change":
                    channels_by_prog[msg.program] = msg.channel
                elif msg.type == "note_on":
                    if msg.channel == DRUM_CHANNEL:
                        drum_channels.add(msg.channel)
        self.assertEqual(len(set(channels_by_prog.values())), 15)
        self.assertNotIn(DRUM_CHANNEL, channels_by_prog.values())
        self.assertEqual(drum_channels, {DRUM_CHANNEL})

    def test_encode_midi_preserves_legacy_channels(self):
        plan = MusicPlan(90, "C", "major", (4, 4), 1, "pop", LEGACY_ROLE_ORDER, ())
        score = arrange(plan)
        midi = MidiFile(file=BytesIO(encode_midi(plan, score)))
        seen = {}
        for track in midi.tracks[1:]:
            for msg in track:
                if msg.type == "program_change":
                    seen[msg.program] = msg.channel
                    break
        for role in LEGACY_ROLE_ORDER:
            prog = INSTRUMENTS[role][2]
            if prog is not None:
                self.assertEqual(seen[prog], INSTRUMENTS[role][3])

    def test_match_gm_program_and_decode_midi(self):
        self.assertEqual(match_gm_program(65), ("alto_sax", False))
        self.assertEqual(match_gm_program(107), ("guzheng", False))
        # GM 64 (Soprano Sax) is in Reed family (64..71), nearest is alto_sax (65), not flute (73)
        inst, approx = match_gm_program(64)
        self.assertEqual(inst, "alto_sax")
        self.assertTrue(approx)

        mf = MidiFile(type=1, ticks_per_beat=480)
        t1 = MidiTrack()
        t1.append(Message("program_change", channel=0, program=65, time=0))
        t1.append(Message("note_on", channel=0, note=69, velocity=90, time=0))
        t1.append(Message("note_off", channel=0, note=69, velocity=0, time=480))
        t2 = MidiTrack()
        t2.append(Message("program_change", channel=1, program=64, time=0))
        t2.append(Message("note_on", channel=1, note=72, velocity=90, time=0))
        t2.append(Message("note_off", channel=1, note=72, velocity=0, time=480))
        mf.tracks.extend([t1, t2])
        buf = BytesIO()
        mf.save(file=buf)

        plan, score = decode_midi(buf.getvalue())
        self.assertEqual(score.tracks[0].role, "alto_sax")
        self.assertEqual(score.tracks[1].instrument, "alto_sax")
        self.assertTrue(any("程序编号最接近" in w for w in plan.warnings))

    def test_decode_midi_keeps_programs_scoped_per_track_on_shared_channel(self):
        mf = MidiFile(type=1, ticks_per_beat=480)
        conductor = MidiTrack()
        violin_track = MidiTrack()
        violin_track.append(Message("program_change", channel=0, program=40, time=0))
        violin_track.append(Message("note_on", channel=0, note=69, velocity=90, time=480))
        violin_track.append(Message("note_off", channel=0, note=69, velocity=0, time=480))
        piano_track = MidiTrack()
        piano_track.append(Message("program_change", channel=0, program=0, time=0))
        piano_track.append(Message("note_on", channel=0, note=60, velocity=90, time=0))
        piano_track.append(Message("note_off", channel=0, note=60, velocity=0, time=480))
        mf.tracks.extend([conductor, violin_track, piano_track])
        buf = BytesIO()
        mf.save(file=buf)

        _, score = decode_midi(buf.getvalue())
        self.assertEqual(score.tracks[0].role, "violin")
        self.assertEqual(score.tracks[1].role, "piano")

    def test_local_midi_and_remote_planner_support_expanded_instruments(self):
        self.assertEqual(_track_instrument_spec({"role": "track-1", "instrument": "guzheng"}), (107, False))
        self.assertEqual(_track_instrument_spec({"role": "trumpet"}), (56, False))
        self.assertEqual(_track_instrument_spec({"role": "drums"}), (0, True))
        self.assertEqual(_track_instrument_spec({"role": "track-2", "instrument": "vocal"}), (73, False))

        grouped = grouped_role_prompt_map()
        self.assertIn("ethnic", grouped)
        self.assertIn("guzheng", grouped["ethnic"])
        self.assertIn("guzheng", PLAN_OPTIONS)
        self.assertIn("brass", PLAN_OPTIONS)

        parsed = _validate_response({
            "type": "generate",
            "plan": {
                "tempo": 88,
                "key": "A",
                "mode": "minor",
                "meter": [4, 4],
                "bars": 4,
                "style": "cinematic",
                "tracks": ["guzheng", "erhu", "cello", "drums"],
            },
        })
        self.assertEqual(parsed["plan"]["tracks"], ["guzheng", "erhu", "cello", "drums"])


class InstrumentHttpTests(unittest.TestCase):
    def setUp(self):
        self.store = ProjectStore(":memory:")
        self.addCleanup(self.store.close)
        self.server = WorkbenchServer(
            ("127.0.0.1", 0),
            RemotePlanner.empty(),
            self.store,
            local_midi=LocalMidiClient(enabled=False),
        )
        self.addCleanup(self.server.server_close)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.shutdown)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def test_instruments_api_and_preferences_persistence(self):
        with urlopen(f"{self.base_url}/instruments.js", timeout=2) as res:
            self.assertEqual(res.status, 200)
            inst_js = res.read().decode("utf-8")
            self.assertIn("loadInstrumentCatalog", inst_js)
            self.assertIn("renderTrackCards", inst_js)
            self.assertNotIn("renderTracks(", inst_js)

        for asset, symbol in (("/audio.js", "scheduleNote"), ("/pianoroll.js", "renderPianoFor")):
            with urlopen(f"{self.base_url}{asset}", timeout=2) as res:
                self.assertEqual(res.status, 200)
                self.assertIn(symbol, res.read().decode("utf-8"))

        with urlopen(f"{self.base_url}/api/instruments", timeout=2) as res:
            catalog = json.load(res)
        self.assertEqual(len(catalog["categories"]), 10)
        self.assertEqual(len(catalog["instruments"]), 64)
        self.assertIn("piano", catalog["preferences"]["favorites"])
        self.assertEqual(catalog["preferences"]["hidden"], [])

        # Update favorites, hidden, recent (with dedup and truncation > 12)
        recent_in = ["guzheng", "trumpet", "erhu", "guzheng", "piano", "violin", "cello", "flute",
                     "pad", "bass", "organ", "harp", "banjo", "marimba"]
        req = Request(
            f"{self.base_url}/api/settings/instruments",
            method="PUT",
            headers={"Content-Type": "application/json"},
            data=json.dumps({
                "favorites": ["guzheng", "piano"],
                "hidden": ["accordion", "tubular_bells"],
                "recent": recent_in,
            }).encode(),
        )
        with urlopen(req, timeout=2) as res:
            updated = json.load(res)["preferences"]
        self.assertEqual(updated["favorites"], ["guzheng", "piano"])
        self.assertEqual(updated["hidden"], ["accordion", "tubular_bells"])
        self.assertEqual(len(updated["recent"]), 12)
        self.assertEqual(updated["recent"][0], "guzheng")

        with urlopen(f"{self.base_url}/api/instruments", timeout=2) as res:
            reloaded = json.load(res)
        self.assertEqual(reloaded["preferences"], updated)

        # Hidden instruments MUST still be valid in plan/score/edits
        plan = MusicPlan(90, "C", "major", (4, 4), 1, "pop", ("accordion",), ())
        score = arrange(plan)
        plan_dict = {**asdict(plan), "meter": list(plan.meter), "tracks": list(plan.tracks), "warnings": []}
        score_dict = asdict(score)
        new_plan, new_score = apply_edits(
            plan_dict, score_dict, [{"type": "set_instrument", "track": "accordion", "instrument": "tubular_bells"}]
        )
        validate_plan(new_plan, editable=True)
        validate_score(new_plan, new_score)

        # Invalid instrument ID -> 400
        bad_req = Request(
            f"{self.base_url}/api/settings/instruments",
            method="PUT",
            headers={"Content-Type": "application/json"},
            data=json.dumps({"favorites": ["not_an_instrument"]}).encode(),
        )
        with self.assertRaises(HTTPError) as err:
            urlopen(bad_req, timeout=2)
        self.assertEqual(err.exception.code, 400)

        # Hiding ALL pitched non-vocal instruments -> 400
        all_pitched = [s.id for s in INSTRUMENT_CATALOG if not s.is_drum and not s.is_vocal]
        hide_all_req = Request(
            f"{self.base_url}/api/settings/instruments",
            method="PUT",
            headers={"Content-Type": "application/json"},
            data=json.dumps({"hidden": all_pitched}).encode(),
        )
        with self.assertRaises(HTTPError) as err2:
            urlopen(hide_all_req, timeout=2)
        self.assertEqual(err2.exception.code, 400)

        # Reset -> restores defaults
        reset_req = Request(
            f"{self.base_url}/api/settings/instruments",
            method="PUT",
            headers={"Content-Type": "application/json"},
            data=json.dumps({"reset": True}).encode(),
        )
        with urlopen(reset_req, timeout=2) as res:
            reset_prefs = json.load(res)["preferences"]
        self.assertEqual(reset_prefs["hidden"], [])
        self.assertEqual(reset_prefs["recent"], [])
        self.assertIn("piano", reset_prefs["favorites"])
