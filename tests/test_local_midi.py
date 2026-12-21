import json
import os
import socket
import sys
import threading
import unittest
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import httpx

from musiccraft.local_midi import (
    LocalMidiClient,
    MidiWorkerManager,
    bars_for_timeline_range,
    merge_infilled_score,
    parse_bool_env,
    validate_local_midi_url,
)
from musiccraft.midi import PPQ, arrange, encode_midi
from musiccraft.planner import MusicPlan
from musiccraft.projects import ProjectStore
from musiccraft.remote_planner import RemotePlanner, _validate_response
from musiccraft.server import WorkbenchServer


class _MockSidecarHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        return

    def do_GET(self):
        if self.path == "/health":
            body = json.dumps(
                {
                    "ok": True,
                    "model": "prism_medium",
                    "loaded": self.server.loaded,
                    "busy": False,
                    "device": "cuda",
                    "vram_allocated_mb": 360.0 if self.server.loaded else 0.0,
                    "vram_total_mb": 4096.0,
                    "model_dim_options": [4, 8, 12, 16],
                    "supported_meters": [[4, 4], [3, 4], [6, 8]],
                    "controls": {"density": True, "genre": True, "key_signature": True, "temperature": True},
                    **getattr(self.server, "health_override", {}),
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length) or b"{}")
        self.server.calls.append((self.path, payload))

        status, resp = self.server.responder(self.path, payload)
        body = json.dumps(resp).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class LocalMidiTests(unittest.TestCase):
    def setUp(self):
        self.store = ProjectStore(":memory:")
        self.addCleanup(self.store.close)
        self.project = self.store.create("Local MIDI Test")

    def start_sidecar(self, responder):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _MockSidecarHandler)
        server.loaded = True
        server.calls = []
        server.responder = responder
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server, f"http://127.0.0.1:{server.server_port}"

    def start_workbench(self, planner=None, local_midi=None):
        server = WorkbenchServer(
            ("127.0.0.1", 0),
            planner or RemotePlanner.empty(),
            self.store,
            local_midi=local_midi,
        )
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def test_loopback_url_validation_and_trust_env_false(self):
        for good in ("http://127.0.0.1:8010", "http://localhost:8010/", "http://[::1]:8010"):
            self.assertTrue(validate_local_midi_url(good).startswith("http://"))
        for bad in (
            "",
            "https://127.0.0.1:8010",
            "http://example.com:8010",
            "http://192.168.1.5:8010",
            "http://user@127.0.0.1:8010",
            "http://127.0.0.1:8010?q=1",
            "http://127.0.0.1:8010#frag",
            "http://127.0.0.1:8010/../secret",
        ):
            with self.assertRaises(ValueError):
                validate_local_midi_url(bad)

        client = LocalMidiClient(enabled=True, base_url="http://127.0.0.1:8010")
        with patch("musiccraft.local_midi.httpx.request") as mock_req:
            mock_req.return_value = httpx.Response(
                200,
                json={"ok": True},
                request=httpx.Request("GET", "http://127.0.0.1:8010/health"),
            )
            self.assertEqual(client.health(), {"ok": True})
            _, kwargs = mock_req.call_args
            self.assertIs(kwargs["trust_env"], False)
            self.assertIs(kwargs["follow_redirects"], False)

    def test_non_aligned_timeline_range_and_merge_truncation_and_unique_ids(self):
        plan = {"meter": [4, 4], "bars": 4}
        first_bar, last_bar, bar_ticks = bars_for_timeline_range(plan, 2000, 4000, PPQ)
        self.assertEqual((first_bar, last_bar, bar_ticks), (1, 2, 1920))

        score = {
            "ppq": PPQ,
            "length_ticks": 4 * 1920,
            "tracks": [
                {
                    "role": "piano",
                    "name": "钢琴",
                    "instrument": None,
                    "muted": False,
                    "notes": [
                        {"id": "piano-infill-1", "pitch": 60, "tick": 0, "duration": 480, "velocity": 80},
                        {"id": "cross", "pitch": 64, "tick": 1440, "duration": 960, "velocity": 75},
                        {"id": "inside", "pitch": 67, "tick": 2400, "duration": 480, "velocity": 70},
                        {"id": "after", "pitch": 72, "tick": 5760, "duration": 480, "velocity": 85},
                    ],
                },
                {
                    "role": "bass",
                    "name": "贝斯",
                    "instrument": None,
                    "muted": False,
                    "notes": [{"id": "bass-1", "pitch": 36, "tick": 1920, "duration": 480, "velocity": 90}],
                },
            ],
        }
        generated = {
            "piano": [
                {"pitch": 62, "tick": 1800, "duration": 240, "velocity": 80},  # before range -> skipped
                {"pitch": 65, "tick": 1920, "duration": 480, "velocity": 88},
                {"pitch": 69, "tick": 5500, "duration": 1000, "velocity": 92},  # clamped to 5760-5500=260
                {"pitch": 71, "tick": 5760, "duration": 240, "velocity": 80},  # >= range_end -> skipped
            ]
        }
        merged = merge_infilled_score(score, generated, 1920, 5760)
        piano_notes = merged["tracks"][0]["notes"]
        self.assertEqual([n["id"] for n in piano_notes], ["piano-infill-1", "cross", "piano-infill-2", "piano-infill-3", "after"])
        cross = next(n for n in piano_notes if n["id"] == "cross")
        self.assertEqual(cross["duration"], 480)
        clamped = next(n for n in piano_notes if n["id"] == "piano-infill-3")
        self.assertEqual(clamped["duration"], 260)
        self.assertEqual(merged["tracks"][1]["notes"], score["tracks"][1]["notes"])

    def test_infill_http_protection_custom_tracks_and_version_conflict(self):
        plan = MusicPlan(100, "C", "major", (4, 4), 4, "pop", ("piano",), ())
        score = asdict(arrange(plan))
        score["tracks"].extend(
            [
                {
                    "role": "track-1",
                    "name": "副钢琴",
                    "instrument": "piano",
                    "muted": False,
                    "notes": [],
                },
                {
                    "role": "track-2",
                    "name": "主唱",
                    "instrument": "vocal",
                    "muted": False,
                    "voice_bank": "0" * 32,
                    "root_pitch": 60,
                    "notes": [
                        {
                            "id": "v1",
                            "pitch": 64,
                            "tick": 0,
                            "duration": 480,
                            "velocity": 80,
                            "vocal": {"lyric": "啊", "pinyin": "a"},
                        },
                        {
                            "id": "v2",
                            "pitch": 67,
                            "tick": 1920,
                            "duration": 480,
                            "velocity": 85,
                            "vocal": {"lyric": "咿", "pinyin": "yi"},
                        },
                    ],
                },
                {
                    "role": "track-3",
                    "name": "静音轨",
                    "instrument": "pad",
                    "muted": True,
                    "notes": [{"id": "m1", "pitch": 60, "tick": 0, "duration": 480, "velocity": 60}],
                },
            ]
        )
        plan_dict = {**asdict(plan), "tracks": [t["role"] for t in score["tracks"]]}
        midi = encode_midi(
            MusicPlan(100, "C", "major", (4, 4), 4, "pop", tuple(plan_dict["tracks"]), ()),
            arrange(plan),
        )
        self.store.save_version(self.project.id, "init", plan_dict, score, midi)

        def responder(path, payload):
            if path == "/infill":
                return 200, {
                    "model": "prism_medium",
                    "tracks": [
                        {
                            "role": t["role"],
                            "notes": [{"pitch": 72, "tick": 1920, "duration": 480, "velocity": 90}],
                        }
                        for t in payload["tracks"]
                        if t["target"]
                    ],
                }
            return 200, {"ok": True}

        sidecar, sidecar_url = self.start_sidecar(responder)
        base_url = self.start_workbench(
            local_midi=LocalMidiClient(enabled=True, base_url=sidecar_url)
        )
        infill_url = f"{base_url}/api/projects/{self.project.id}/infill"

        # 1. Stale version -> 409 without calling sidecar
        stale = {"expected_version": 99, "timeline_range": {"start_tick": 1920, "end_tick": 3840}, "target_tracks": ["track-1"]}
        with self.assertRaises(HTTPError) as err:
            urlopen(Request(infill_url, data=json.dumps(stale).encode()), timeout=2)
        self.assertEqual(err.exception.code, 409)
        self.assertEqual(sidecar.calls, [])

        # 2. Muted track as target -> 422
        muted_req = {"expected_version": 1, "timeline_range": {"start_tick": 1920, "end_tick": 3840}, "target_tracks": ["track-3"]}
        with self.assertRaises(HTTPError) as err:
            urlopen(Request(infill_url, data=json.dumps(muted_req).encode()), timeout=2)
        self.assertEqual(err.exception.code, 422)

        # 3. Vocal track without allow_vocal_overwrite -> 422
        vocal_req = {"expected_version": 1, "timeline_range": {"start_tick": 1920, "end_tick": 3840}, "target_tracks": ["track-2"]}
        with self.assertRaises(HTTPError) as err:
            urlopen(Request(infill_url, data=json.dumps(vocal_req).encode()), timeout=2)
        self.assertEqual(err.exception.code, 422)

        # 4. Empty custom track-1 infill succeeds; muted and non-target vocal tracks are ignored in payload
        ok_req = {"expected_version": 1, "timeline_range": {"start_tick": 1920, "end_tick": 3840}, "target_tracks": ["track-1"]}
        with urlopen(Request(infill_url, data=json.dumps(ok_req).encode()), timeout=2) as resp:
            self.assertEqual(resp.status, 201)
            body = json.load(resp)
            self.assertEqual(body["version"], 2)
            self.assertEqual(body["bars"], [2, 2])
        sent_tracks = {t["role"]: t for t in sidecar.calls[-1][1]["tracks"]}
        self.assertTrue(sent_tracks["track-2"]["ignore"])
        self.assertEqual(sent_tracks["track-2"]["notes"], [])
        self.assertTrue(sent_tracks["track-3"]["ignore"])
        self.assertFalse(sent_tracks["piano"]["ignore"])

        v2 = self.store.version(self.project.id, 2)
        v2_tracks = {t["role"]: t for t in v2["score"]["tracks"]}
        self.assertEqual(len(v2_tracks["track-1"]["notes"]), 1)
        self.assertEqual(v2_tracks["track-1"]["instrument"], "piano")
        self.assertEqual(v2_tracks["track-2"]["notes"], score["tracks"][2]["notes"])

        # 5. Vocal overwrite allowed clears vocal in target bar while preserving bar 1 vocal note
        vocal_ok = {
            "expected_version": 2,
            "timeline_range": {"start_tick": 1920, "end_tick": 3840},
            "target_tracks": ["track-2"],
            "allow_vocal_overwrite": True,
        }
        with urlopen(Request(infill_url, data=json.dumps(vocal_ok).encode()), timeout=2) as resp:
            self.assertEqual(resp.status, 201)
        v3 = self.store.version(self.project.id, 3)
        v3_vocal = next(t for t in v3["score"]["tracks"] if t["role"] == "track-2")
        self.assertEqual(v3_vocal["notes"][0]["vocal"], {"lyric": "啊", "pinyin": "a"})
        self.assertNotIn("vocal", v3_vocal["notes"][1])

        # 6. Draft mode infill works on unsaved edits without committing a DB version
        draft_score = json.loads(json.dumps(v3["score"]))
        draft_score["tracks"][0]["notes"].append({
            "id": "piano-unsaved-bar1", "pitch": 67, "tick": 0, "duration": 480, "velocity": 85,
        })
        draft_req = {
            "commit": False,
            "draft": {"plan": v3["plan"], "score": draft_score},
            "timeline_range": {"start_tick": 1920, "end_tick": 3840},
            "target_tracks": ["track-1"],
        }
        with urlopen(Request(infill_url, data=json.dumps(draft_req).encode()), timeout=2) as resp:
            self.assertEqual(resp.status, 200)
            draft_body = json.load(resp)
        self.assertFalse(draft_body["committed"])
        self.assertEqual(draft_body["bars"], [2, 2])
        self.assertTrue(any(n["id"] == "piano-unsaved-bar1" for n in draft_body["score"]["tracks"][0]["notes"]))
        self.assertIsNone(self.store.version(self.project.id, 4))

    def test_error_mapping_and_settings_and_health_routes(self):
        state = {"status": 429, "body": {"error": "busy"}}

        def responder(path, payload):
            if path == "/unload":
                return 200, {"ok": True, "loaded": False}
            return state["status"], state["body"]

        _, sidecar_url = self.start_sidecar(responder)
        base_url = self.start_workbench(local_midi=LocalMidiClient(enabled=False))
        infill_url = f"{base_url}/api/projects/{self.project.id}/infill"
        plan = MusicPlan(90, "C", "major", (4, 4), 4, "pop", ("piano",), ())
        score = asdict(arrange(plan))
        self.store.save_version(self.project.id, "v1", json.loads(json.dumps(asdict(plan))), score, encode_midi(plan, arrange(plan)))

        # Disabled -> 503
        req_body = {"expected_version": 1, "timeline_range": {"start_tick": 0, "end_tick": 1920}, "target_tracks": ["piano"]}
        with self.assertRaises(HTTPError) as err:
            urlopen(Request(infill_url, data=json.dumps(req_body).encode()), timeout=2)
        self.assertEqual(err.exception.code, 503)

        # Configure via PUT /api/settings/local-midi
        cfg = {"enabled": True, "base_url": sidecar_url, "timeout": 15, "use_for_generate": True, "fallback_to_arrange": True}
        with urlopen(Request(f"{base_url}/api/settings/local-midi", method="PUT", data=json.dumps(cfg).encode()), timeout=2) as resp:
            self.assertEqual(json.load(resp)["enabled"], True)

        with urlopen(f"{base_url}/api/local-midi/health", timeout=2) as resp:
            health = json.load(resp)
            self.assertTrue(health["reachable"])
            self.assertEqual(health["model"], "prism_medium")

        for code in (422, 429, 502, 503):
            state["status"] = code
            with self.assertRaises(HTTPError) as err:
                urlopen(Request(infill_url, data=json.dumps(req_body).encode()), timeout=2)
            self.assertEqual(err.exception.code, code)

        with patch("musiccraft.local_midi.httpx.request", side_effect=httpx.ReadTimeout("slow")):
            with self.assertRaises(HTTPError) as err:
                urlopen(Request(infill_url, data=json.dumps(req_body).encode()), timeout=2)
            self.assertEqual(err.exception.code, 504)

        with urlopen(Request(f"{base_url}/api/local-midi/unload", method="POST", data=b"{}"), timeout=2) as resp:
            self.assertEqual(json.load(resp)["loaded"], False)

    def test_messages_generate_uses_sidecar_and_falls_back_to_arrange(self):
        mode_state = {"fail": False}

        def responder(path, payload):
            if mode_state["fail"]:
                return 422, {"error": "unsupported meter 6/8"}
            return 200, {
                "model": "prism_medium",
                "tracks": [
                    {"role": "piano", "notes": [{"pitch": 77, "tick": 0, "duration": 480, "velocity": 95}]},
                    {"role": "bass", "notes": [{"pitch": 40, "tick": 0, "duration": 480, "velocity": 90}]},
                ],
            }

        _, sidecar_url = self.start_sidecar(responder)
        base_url = self.start_workbench(
            planner=RemotePlanner("https://example.invalid", "test"),
            local_midi=LocalMidiClient(enabled=True, base_url=sidecar_url, use_for_generate=True, fallback_to_arrange=True),
        )
        gen_resp = {
            "type": "generate",
            "plan": {"tempo": 100, "key": "C", "mode": "major", "meter": [4, 4], "bars": 4, "style": "pop", "tracks": ["piano", "bass"]},
            "seed_melody": [{"degree": 0, "tick": 0, "duration": 480}, {"degree": 2, "tick": 480, "duration": 480}],
        }
        with patch.object(RemotePlanner, "plan", return_value=gen_resp):
            with urlopen(Request(f"{base_url}/api/projects/{self.project.id}/messages", data=json.dumps({"text": "make pop"}).encode()), timeout=2) as resp:
                self.assertEqual(json.load(resp)["version"], 1)
        v1 = self.store.version(self.project.id, 1)
        self.assertEqual(v1["score"]["tracks"][0]["notes"][0]["pitch"], 77)

        # Fallback to arrange() on second project when sidecar returns 422
        p2 = self.store.create("Fallback")
        mode_state["fail"] = True
        with patch.object(RemotePlanner, "plan", return_value=gen_resp):
            with urlopen(Request(f"{base_url}/api/projects/{p2.id}/messages", data=json.dumps({"text": "make pop"}).encode()), timeout=2) as resp:
                self.assertEqual(json.load(resp)["version"], 1)
        v2 = self.store.version(p2.id, 1)
        self.assertTrue(any("已回退至内置规则编曲" in w for w in v2["plan"]["warnings"]))
        self.assertGreater(len(v2["score"]["tracks"][0]["notes"]), 1)

    def test_health_authoritative_flags_boolean_notes_and_web_assets(self):
        sidecar, sidecar_url = self.start_sidecar(lambda path, payload: (200, {}))
        sidecar.health_override = {"enabled": False, "reachable": False}
        base_url = self.start_workbench(
            local_midi=LocalMidiClient(enabled=True, base_url=sidecar_url)
        )
        with urlopen(f"{base_url}/api/local-midi/health", timeout=2) as resp:
            health = json.load(resp)
            self.assertIs(health["enabled"], True)
            self.assertIs(health["reachable"], True)

        with urlopen(f"{base_url}/", timeout=2) as resp:
            html = resp.read().decode("utf-8")
            for marker in ("back-to-project", "local-midi-form", "infill-panel"):
                self.assertIn(marker, html)
        with urlopen(f"{base_url}/app.js", timeout=2) as resp:
            js = resp.read().decode("utf-8")
            self.assertIn("toggleUtilityTab", js)

        score = {
            "ppq": PPQ,
            "length_ticks": 4 * 1920,
            "tracks": [{"role": "piano", "name": "钢琴", "instrument": None, "muted": False, "notes": []}],
        }
        for bad_field in ("tick", "pitch", "duration", "velocity"):
            bad_note = {"tick": 0, "pitch": 60, "duration": 480, "velocity": 80, bad_field: True}
            with self.assertRaises(ValueError):
                merge_infilled_score(score, {"piano": [bad_note]}, 0, 1920)

    def test_local_first_defaults_and_new_project_ui_markers(self):
        defaults = LocalMidiClient.default()
        self.assertTrue(defaults.enabled)
        self.assertTrue(defaults.use_for_generate)
        self.assertTrue(defaults.fallback_to_arrange)

        base_url = self.start_workbench(local_midi=LocalMidiClient(enabled=False))
        with urlopen(f"{base_url}/", timeout=2) as resp:
            html = resp.read().decode("utf-8")
            for marker in ("new-project-dialog", "new-project-prompt", "local-connection-status"):
                self.assertIn(marker, html)

    def test_remote_llm_directed_orchestration_and_hybrid_edits(self):
        def responder(path, payload):
            if path == "/generate":
                return 200, {
                    "model": "prism_medium",
                    "tracks": [
                        {"role": "piano", "notes": [{"pitch": 60, "tick": 0, "duration": 480, "velocity": 90}]},
                        {"role": "bass", "notes": [{"pitch": 36, "tick": 0, "duration": 480, "velocity": 85}]},
                    ],
                }
            mode = payload.get("mode", "infill")
            if mode == "extend_ar":
                return 200, {
                    "model": "prism_medium",
                    "mode": "extend_ar",
                    "tracks": [
                        {"role": t["role"], "notes": [{"pitch": 62, "tick": 4 * 1920, "duration": 480, "velocity": 88}]}
                        for t in payload["tracks"]
                        if t["target"]
                    ],
                }
            if mode == "track_ar":
                return 200, {
                    "model": "prism_medium",
                    "mode": "track_ar",
                    "tracks": [
                        {"role": t["role"], "notes": [{"pitch": 72, "tick": 0, "duration": 480, "velocity": 84}]}
                        for t in payload["tracks"]
                        if t["target"]
                    ],
                }
            return 200, {
                "model": "prism_medium",
                "mode": "infill",
                "tracks": [
                    {"role": t["role"], "notes": [{"pitch": 67, "tick": 1920, "duration": 480, "velocity": 92}]}
                    for t in payload["tracks"]
                    if t["target"]
                ],
            }

        sidecar, sidecar_url = self.start_sidecar(responder)
        base_url = self.start_workbench(
            planner=RemotePlanner("https://example.invalid", "test"),
            local_midi=LocalMidiClient(enabled=True, base_url=sidecar_url, use_for_generate=True, fallback_to_arrange=True),
        )
        msg_url = f"{base_url}/api/projects/{self.project.id}/messages"

        # 1. Generate without seed_melody + with generation_options
        gen_resp = {
            "type": "generate",
            "plan": {"tempo": 95, "key": "C", "mode": "major", "meter": [4, 4], "bars": 4, "style": "pop", "tracks": ["piano", "bass"]},
            "generation_options": {"track_density": {"piano": "high"}, "temperature": 1.1},
        }
        _validate_response(gen_resp)
        with patch.object(RemotePlanner, "plan", return_value=gen_resp):
            with urlopen(Request(msg_url, data=json.dumps({"text": "generate"}).encode()), timeout=3) as resp:
                body = json.load(resp)
                self.assertEqual(body["version"], 1)
                self.assertEqual(body["engine"], "midi_gpt")
        self.assertEqual(sidecar.calls[-1][0], "/generate")
        self.assertEqual(sidecar.calls[-1][1]["options"], {"track_density": {"piano": "high"}, "temperature": 1.1})
        turns = self.store.turns(self.project.id, self.project.id)
        self.assertEqual(json.loads(turns[-1]["content"])["engine"], "midi_gpt")

        # 2. compose_section subrange with remix + style (bars inferred from timeline_range)
        edit_infill = {
            "type": "edit",
            "operations": [
                {
                    "type": "compose_section",
                    "tracks": ["piano"],
                    "style": "jazz",
                    "remix": {"amount": 0.7, "mode": "pitch"},
                }
            ],
        }
        with patch.object(RemotePlanner, "plan", return_value=edit_infill):
            req = {"text": "jazz this section", "version": 1, "timeline_range": {"start_tick": 1920, "end_tick": 3840, "version": 1}}
            with urlopen(Request(msg_url, data=json.dumps(req).encode()), timeout=3) as resp:
                body = json.load(resp)
                self.assertEqual(body["version"], 2)
                self.assertEqual(body["engine"], "midi_gpt")
        self.assertEqual(sidecar.calls[-1][0], "/infill")
        self.assertEqual(sidecar.calls[-1][1]["plan"]["style"], "jazz")
        self.assertEqual(sidecar.calls[-1][1]["options"]["remix"], {"amount": 0.7, "mode": "pitch"})

        # 3. compose_section "all" -> /compose mode=track_ar
        edit_all = {"type": "edit", "operations": [{"type": "compose_section", "tracks": ["bass"], "bars": "all"}]}
        with patch.object(RemotePlanner, "plan", return_value=edit_all):
            with urlopen(Request(msg_url, data=json.dumps({"text": "rewrite bass", "version": 2}).encode()), timeout=3) as resp:
                self.assertEqual(json.load(resp)["version"], 3)
        self.assertEqual(sidecar.calls[-1][0], "/compose")
        self.assertEqual(sidecar.calls[-1][1]["mode"], "track_ar")

        # 4. Combined update_plan (extend 4->8 + add violin) + deterministic transpose -> hybrid
        sidecar.calls.clear()
        edit_hybrid = {
            "type": "edit",
            "operations": [
                {"type": "update_plan", "changes": {"bars": 8, "tracks": ["piano", "bass", "violin"]}},
                {"type": "transpose_notes", "track": "violin", "selection": {"all": True}, "semitones": 2},
            ],
        }
        with patch.object(RemotePlanner, "plan", return_value=edit_hybrid):
            with urlopen(Request(msg_url, data=json.dumps({"text": "extend and add violin", "version": 3}).encode()), timeout=3) as resp:
                body = json.load(resp)
                self.assertEqual(body["version"], 4)
                self.assertEqual(body["engine"], "hybrid")
        self.assertEqual([c[1]["mode"] for c in sidecar.calls], ["extend_ar", "track_ar"])
        v4 = self.store.version(self.project.id, 4)
        violin_notes = next(t for t in v4["score"]["tracks"] if t["role"] == "violin")["notes"]
        self.assertEqual(violin_notes[0]["pitch"], 74)  # 72 + 2 transposed

        # 5. update_plan with fill_new_bars=False skips extend_ar
        sidecar.calls.clear()
        edit_blank = {
            "type": "edit",
            "operations": [{"type": "update_plan", "changes": {"bars": 12}, "fill_new_bars": False}],
        }
        with patch.object(RemotePlanner, "plan", return_value=edit_blank):
            with urlopen(Request(msg_url, data=json.dumps({"text": "add 4 empty bars", "version": 4}).encode()), timeout=3) as resp:
                body = json.load(resp)
                self.assertEqual(body["version"], 5)
                self.assertEqual(body["engine"], "deterministic")
        self.assertEqual(sidecar.calls, [])

        # 6. Exceeding MAX_NEURAL_OPERATIONS -> 422
        too_many = {
            "type": "edit",
            "operations": [
                {"type": "compose_section", "tracks": ["piano"], "bars": [1, 1]} for _ in range(4)
            ],
        }
        with patch.object(RemotePlanner, "plan", return_value=too_many):
            with self.assertRaises(HTTPError) as err:
                urlopen(Request(msg_url, data=json.dumps({"text": "too many", "version": 5}).encode()), timeout=3)
            self.assertEqual(err.exception.code, 422)

    def test_offline_sidecar_fast_fallback_for_all_compose_operations(self):
        # Allocate an unused port by binding and closing immediately.
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            dead_port = s.getsockname()[1]

        base_url = self.start_workbench(
            planner=RemotePlanner("https://example.invalid", "test"),
            local_midi=LocalMidiClient(enabled=True, base_url=f"http://127.0.0.1:{dead_port}", use_for_generate=True, fallback_to_arrange=True),
        )
        msg_url = f"{base_url}/api/projects/{self.project.id}/messages"

        gen_resp = {
            "type": "generate",
            "plan": {"tempo": 100, "key": "C", "mode": "major", "meter": [4, 4], "bars": 4, "style": "pop", "tracks": ["piano", "bass"]},
        }
        with patch.object(RemotePlanner, "plan", return_value=gen_resp):
            with urlopen(Request(msg_url, data=json.dumps({"text": "gen"}).encode()), timeout=5) as resp:
                body = json.load(resp)
                self.assertEqual(body["version"], 1)
                self.assertEqual(body["engine"], "rule_fallback")
        v1 = self.store.version(self.project.id, 1)
        self.assertGreater(len(v1["score"]["tracks"][0]["notes"]), 0)
        self.assertTrue(any("已回退至内置规则编曲" in w for w in v1["plan"]["warnings"]))

        edit_fallback = {
            "type": "edit",
            "operations": [
                {"type": "compose_section", "tracks": ["piano"], "bars": [2, 3]},
                {"type": "update_plan", "changes": {"bars": 8, "tracks": ["piano", "bass", "flute"]}},
            ],
        }
        with patch.object(RemotePlanner, "plan", return_value=edit_fallback):
            with urlopen(Request(msg_url, data=json.dumps({"text": "compose and extend"}).encode()), timeout=5) as resp:
                body = json.load(resp)
                self.assertEqual(body["version"], 2)
                self.assertEqual(body["engine"], "rule_fallback")
        v2 = self.store.version(self.project.id, 2)
        self.assertEqual([t["role"] for t in v2["score"]["tracks"]], ["piano", "bass", "flute"])
        flute_notes = next(t for t in v2["score"]["tracks"] if t["role"] == "flute")["notes"]
        self.assertGreater(len(flute_notes), 0)
        piano_extended = [n for n in v2["score"]["tracks"][0]["notes"] if n["tick"] >= 4 * 1920]
        self.assertGreater(len(piano_extended), 0)

    def test_composer_does_not_fallback_on_429_busy_or_422_compose_validation(self):
        state = {"status": 429, "body": {"error": "GPU busy"}}

        def responder(path, payload):
            return state["status"], state["body"]

        _, sidecar_url = self.start_sidecar(responder)
        base_url = self.start_workbench(
            planner=RemotePlanner("https://example.invalid", "test"),
            local_midi=LocalMidiClient(enabled=True, base_url=sidecar_url, use_for_generate=True, fallback_to_arrange=True),
        )
        msg_url = f"{base_url}/api/projects/{self.project.id}/messages"

        gen_resp = {
            "type": "generate",
            "plan": {"tempo": 100, "key": "C", "mode": "major", "meter": [4, 4], "bars": 4, "style": "pop", "tracks": ["piano", "bass"]},
        }
        with patch.object(RemotePlanner, "plan", return_value=gen_resp):
            with self.assertRaises(HTTPError) as busy_err:
                urlopen(Request(msg_url, data=json.dumps({"text": "gen"}).encode()), timeout=5)
            self.assertEqual(busy_err.exception.code, 429)

        # Save initial version via arrange() (sidecar disabled temporarily)
        plan = MusicPlan(100, "C", "major", (4, 4), 4, "pop", ("piano",), ())
        score = asdict(arrange(plan))
        self.store.save_version(
            self.project.id, "seed", json.loads(json.dumps({**asdict(plan), "meter": list(plan.meter), "tracks": list(plan.tracks)})),
            score, encode_midi(plan, arrange(plan)),
        )

        # compose_section returning 422 validation error must NOT overwrite score with fallback
        state["status"] = 422
        state["body"] = {"error": "span too large"}
        with patch.object(RemotePlanner, "plan", return_value={
            "type": "edit", "operations": [{"type": "compose_section", "tracks": ["piano"], "bars": [1, 4]}]
        }):
            with self.assertRaises(HTTPError) as val_err:
                urlopen(Request(msg_url, data=json.dumps({"text": "recompose"}).encode()), timeout=5)
            self.assertEqual(val_err.exception.code, 422)
        self.assertIsNone(self.store.version(self.project.id, 2))

    def test_parse_bool_env_and_worker_manager_modes(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(parse_bool_env("MUSICCRAFT_WITH_MIDI_WORKER", True))
            self.assertFalse(parse_bool_env("MUSICCRAFT_WITH_MIDI_WORKER", False))
        with patch.dict(os.environ, {"MUSICCRAFT_WITH_MIDI_WORKER": "0"}):
            self.assertFalse(parse_bool_env("MUSICCRAFT_WITH_MIDI_WORKER", True))
        with patch.dict(os.environ, {"MUSICCRAFT_WITH_MIDI_WORKER": "true"}):
            self.assertTrue(parse_bool_env("MUSICCRAFT_WITH_MIDI_WORKER", False))
        with patch.dict(os.environ, {"MUSICCRAFT_WITH_MIDI_WORKER": "maybe"}):
            self.assertTrue(parse_bool_env("MUSICCRAFT_WITH_MIDI_WORKER", True))

        # Disabled
        self.assertEqual(MidiWorkerManager(enabled=False).start(), "disabled")

        # Missing venv/script on an unused port
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            dead_port = s.getsockname()[1]
        missing_mgr = MidiWorkerManager(
            enabled=True,
            base_url=f"http://127.0.0.1:{dead_port}",
            python_path=Path("/nonexistent/midigpt/python"),
        )
        self.assertEqual(missing_mgr.start(), "missing")

        # Reuse pre-existing external sidecar without killing it on stop()
        _, sidecar_url = self.start_sidecar(lambda path, payload: (200, {}))
        reuse_mgr = MidiWorkerManager(enabled=True, base_url=sidecar_url)
        self.assertEqual(reuse_mgr.start(), "reused")
        reuse_mgr.stop()
        with urlopen(f"{sidecar_url}/health", timeout=2) as res:
            self.assertEqual(res.status, 200)

        # Spawn real dummy sidecar process and verify clean shutdown on __exit__
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            worker_port = s.getsockname()[1]
        with TemporaryDirectory() as tmp:
            script = Path(tmp) / "dummy_worker.py"
            script.write_text(
                "import argparse, http.server, json\n"
                "p = argparse.ArgumentParser()\n"
                "p.add_argument('--host'); p.add_argument('--port', type=int)\n"
                "args, _ = p.parse_known_args()\n"
                "class H(http.server.BaseHTTPRequestHandler):\n"
                "  def log_message(self, *a): pass\n"
                "  def do_GET(self):\n"
                "    self.send_response(200); self.end_headers(); self.wfile.write(b'{\"ok\":true}')\n"
                "http.server.HTTPServer((args.host, args.port), H).serve_forever()\n",
                encoding="utf-8",
            )
            mgr = MidiWorkerManager(
                enabled=True,
                base_url=f"http://127.0.0.1:{worker_port}",
                python_path=Path(sys.executable),
                script_path=script,
            )
            with mgr as started:
                self.assertEqual(started.status, "started")
                proc = started._process
                self.assertIsNotNone(proc)
                self.assertIsNone(proc.poll())
            self.assertIsNotNone(proc.poll())
