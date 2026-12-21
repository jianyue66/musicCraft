"""Local HTTP interface for the workbench."""

import argparse
import json
import math
import os
import re
import sqlite3
import zipfile
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, quote, urlsplit

from .composer import ScoreComposer, local_midi_status
from .editing import MAX_OPERATIONS, EditError, apply_edits, validate_plan, validate_score
from .instruments import (
    INSTRUMENT_PREFS_SETTING,
    default_instrument_preferences,
    normalize_instrument_preferences,
    serialize_instrument_catalog,
)
from .local_midi import (
    LOCAL_MIDI_SETTING,
    LocalMidiClient,
    LocalMidiError,
    MidiWorkerManager,
    parse_bool_env,
    validate_generation_options,
)
from .local_voice import (
    DEFAULT_VOICE_WORKER_URL,
    VoiceWorkerError,
    VoiceWorkerManager,
    build_vocal_phrase_plan,
    cache_wav_path,
    render_vocal_phrases,
)
from .lyrics import (
    analyze_lyrics_draft,
    analyze_vocal_lyrics,
    assist_lyrics_draft,
    assist_vocal_lyric,
    generate_vocal_lyrics,
)
from .midi import MusicScore, arrange, encode_midi
from .midi_import import decode_midi
from .pitch_contour import CONTOUR_STYLES, ai_plan_pitch_envelopes, generate_track_pitch_envelopes
from .planner import MusicPlan
from .projects import (
    ConversationChanged,
    ProjectNotFound,
    ProjectStore,
    ScoreVersionChanged,
    default_lyrics_draft,
    normalize_lyrics_draft,
)
from .remote_planner import ContextLimitExceeded, RemotePlanner, RemotePlannerError, RemotePlannerTimeout
from .vocal_arrange import arrange_from_vocal
from .vocal_compile import segment_vocal_phrases
from .vocal_compose import compose_vocal_from_lyrics, recompose_vocal_phrase
from .rhyme import HAN, RhymeBook, data_dir
from .voice import MAX_VOICE_BYTES, VoiceLibrary, lyric_pinyin

ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/audio.js": ("audio.js", "text/javascript; charset=utf-8"),
    "/pianoroll.js": ("pianoroll.js", "text/javascript; charset=utf-8"),
    "/instruments.js": ("instruments.js", "text/javascript; charset=utf-8"),
    "/voice.js": ("voice.js", "text/javascript; charset=utf-8"),
    "/lyrics.js": ("lyrics.js", "text/javascript; charset=utf-8"),
    "/rhyme.js": ("rhyme.js", "text/javascript; charset=utf-8"),
}
MAX_REQUEST_BYTES = 1_048_576
MAX_MANUAL_REQUEST_BYTES = 8 * MAX_REQUEST_BYTES
MAX_PROMPT_LENGTH = 1000
MAX_SESSION_TITLE_LENGTH = 80
REMOTE_MODEL_SETTING = "remote_model"


class WorkbenchServer(ThreadingHTTPServer):
    def __init__(
        self,
        address: tuple[str, int],
        planner: RemotePlanner,
        store: ProjectStore,
        local_midi: LocalMidiClient | None = None,
        voice_worker: VoiceWorkerManager | None = None,
    ) -> None:
        self.planner = planner
        self.local_midi = local_midi if local_midi is not None else _load_local_midi(store)
        self.voice_worker = voice_worker if voice_worker is not None else VoiceWorkerManager(enabled=False)
        self.max_tokens_locked = os.getenv("DEEPSEEK_MAX_TOKENS") is not None
        self.store = store
        self.settings_lock = Lock()
        self.voices = VoiceLibrary(Path(os.getenv("MUSICCRAFT_VOICE_DIR", "voice")).resolve())
        self.voice_cache_dir = Path(os.getenv("MUSICCRAFT_VOICE_CACHE_DIR", "voice_cache")).resolve()
        self.rhymes = RhymeBook(data_dir() / "xinyun.sqlite3")
        super().__init__(address, Handler)

    def update_local_midi(self, payload: dict) -> LocalMidiClient:
        with self.settings_lock:
            client = LocalMidiClient.from_config(payload)
            self.store.save_setting(LOCAL_MIDI_SETTING, json.dumps(client.config(), ensure_ascii=False))
            self.local_midi = client
            return client

    def update_planner(self, payload: dict) -> RemotePlanner:
        with self.settings_lock:
            current = self.planner
            config = {
                **payload,
                "timeout": payload.get("timeout", current.timeout),
                "context_limit": payload.get("context_limit", current.context_limit),
                "max_tokens": current.max_tokens if self.max_tokens_locked else payload.get("max_tokens", current.max_tokens),
            }
            reuse_key = payload.get("api_key", "") == "" and bool(current.api_key)
            if reuse_key:
                config["api_key"] = current.api_key
            planner = RemotePlanner.from_config(config)
            if reuse_key and (planner.provider, planner.endpoint) != (current.provider, current.endpoint):
                raise ValueError("更改 API 格式或 Base URL 时，请输入对应的 API Key。")
            self.store.save_setting(REMOTE_MODEL_SETTING, json.dumps(planner.config(), ensure_ascii=False))
            self.planner = planner
            return planner

    def instrument_preferences(self) -> dict[str, list[str]]:
        saved = self.store.setting(INSTRUMENT_PREFS_SETTING)
        if not saved:
            return default_instrument_preferences()
        try:
            return normalize_instrument_preferences(json.loads(saved))
        except (ValueError, TypeError, RecursionError):
            return default_instrument_preferences()

    def update_instrument_preferences(self, payload: object) -> dict[str, list[str]]:
        with self.settings_lock:
            current = self.instrument_preferences()
            prefs = normalize_instrument_preferences(payload, current=current)
            self.store.save_setting(INSTRUMENT_PREFS_SETTING, json.dumps(prefs, ensure_ascii=False))
            return prefs


class Handler(BaseHTTPRequestHandler):
    server: WorkbenchServer

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        # An SSH tunnel can use a different local port from the server.
        host = self.headers.get("Host", "").lower()
        if not re.fullmatch(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?", host):
            self.send_error(403)
            return False
        origin = self.headers.get("Origin")
        if self.command in {"POST", "PUT", "DELETE"} and origin is not None and origin != f"http://{host}":
            self.send_error(403)
            return False
        return True

    def send_bytes(self, status: int, content_type: str, body: bytes, *, no_store: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if no_store:
            self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status: int, body: dict, *, no_store: bool = False) -> None:
        self.send_bytes(status, "application/json; charset=utf-8",
                        json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode(), no_store=no_store)

    def send_midi(self, body: bytes, filename: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "audio/midi")
        self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(filename, safe='')}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        path = url.path
        if path.startswith("/api/rhyme/"):
            self.query_rhyme(path, parse_qs(url.query))
            return
        if path == "/api/voices":
            self.send_json(200, {"voices": self.server.voices.list()}, no_store=True)
            return
        if path == "/api/voice-worker/status":
            self.send_json(200, self.server.voice_worker.status_snapshot(), no_store=True)
            return
        cache_match = re.fullmatch(r"/api/vocal-cache/([0-9a-f]{16})\.wav", path)
        if cache_match:
            try:
                wav_path = cache_wav_path(self.server.voice_cache_dir, cache_match.group(1))
                if wav_path.is_file():
                    self.send_bytes(200, "audio/wav", wav_path.read_bytes())
                    return
            except ValueError:
                pass
            self.send_json(404, {"error": "找不到该人声乐句缓存。"})
            return
        voice_route = re.fullmatch(r"/api/voices/([0-9a-f]{32})", path)
        if voice_route:
            bank = voice_route.group(1)
            manifest = self.server.voices.manifest(bank)
            if manifest:
                self.send_json(200, manifest)
                return
            self.send_json(404, {"error": "找不到此人声音源。"})
            return
        if path == "/api/settings/remote-model":
            self.send_remote_model(self.server.planner)
            return
        if path == "/api/instruments":
            prefs = self.server.instrument_preferences()
            self.send_json(200, serialize_instrument_catalog(prefs), no_store=True)
            return
        if path == "/api/settings/local-midi":
            self.send_json(200, self.server.local_midi.config(), no_store=True)
            return
        if path == "/api/local-midi/health":
            client = self.server.local_midi
            try:
                data = client.health()
            except LocalMidiError as error:
                self.send_json(200, {"enabled": client.enabled, "reachable": False, "error": str(error)}, no_store=True)
                return
            self.send_json(200, {**data, "enabled": client.enabled, "reachable": True}, no_store=True)
            return
        if path == "/api/projects":
            self.send_json(200, {"projects": [asdict(project) for project in self.server.store.list()]})
            return
        if path.startswith("/api/projects/"):
            parts = path.split("/")
            if len(parts) == 6 and parts[4] == "sessions":
                project_id, session_id = parts[3], parts[5]
                session = self.server.store.session(project_id, session_id)
                if session is None:
                    self.send_json(404, {"error": "会话不存在。"})
                else:
                    self.send_json(200, {"session": asdict(session), "turns": self.server.store.turns(project_id, session_id)})
                return
            if parts[4:5] == ["versions"] and (len(parts) == 6 or (len(parts) == 7 and parts[6] == "midi")):
                try: version = int(parts[5])
                except ValueError: version = 0
                if not 0 < version <= 2**63 - 1:
                    self.send_error(404)
                    return
                if len(parts) == 6:
                    detail = self.server.store.version(parts[3], version)
                    if detail is None: self.send_error(404)
                    else: self.send_json(200, detail)
                    return
                midi = self.server.store.midi(parts[3], version)
                if midi is None: self.send_error(404)
                else:
                    project = self.server.store.get(parts[3])
                    title = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", project.title if project else "未命名 MIDI 项目").strip() or "未命名 MIDI 项目"
                    self.send_midi(midi, f"{title}-版本{version}.mid")
                return
            if len(parts) == 5 and parts[4] == "lyrics-draft":
                draft = self.server.store.get_lyrics_draft(parts[3])
                if draft is None:
                    self.send_json(404, {"error": "项目不存在。"})
                    return
                analysis = self._safe_analyze_lyrics_draft(draft["raw_text"])
                self.send_json(200, {"project_id": parts[3], "lyrics_draft": draft, "analysis": analysis}, no_store=True)
                return
            if len(parts) == 4:
                detail = self.server.store.detail(parts[3])
                if detail is None: self.send_error(404)
                else: self.send_json(200, detail)
                return
        asset = ASSETS.get(path)
        if asset is None:
            self.send_error(404)
            return
        name, content_type = asset
        body = files("musiccraft").joinpath("web", name).read_bytes()
        self.send_bytes(200, content_type, body)

    def do_POST(self) -> None:
        url = urlsplit(self.path)
        path = url.path
        if path == "/api/voices/pinyin":
            payload = self.read_json()
            if payload is None:
                return
            lyrics = payload.get("lyrics") if isinstance(payload, dict) else None
            if not isinstance(lyrics, list) or len(lyrics) > 128 or any(
                not isinstance(lyric, str) or len(lyric) > 100 or re.search(r"[\ud800-\udfff]", lyric)
                for lyric in lyrics
            ):
                self.send_json(400, {"error": "歌词列表无效。"})
                return
            self.send_json(200, {"pinyin": [lyric_pinyin(lyric) for lyric in lyrics]})
            return
        if path == "/api/rhyme/check":
            payload = self.read_json()
            if payload is None:
                return
            text = payload.get("text") if isinstance(payload, dict) else None
            if not isinstance(text, str) or len(text) > 1000 or not HAN.search(text):
                self.send_json(400, {"error": "请输入包含汉字的歌词，最多 1000 字。"})
                return
            try:
                result = self.server.rhymes.check(text)
            except sqlite3.Error:
                self.rhyme_unavailable()
                return
            self.send_json(200, result)
            return
        if path == "/api/voices":
            self.import_voice(url.query)
            return
        if path == "/api/voice-worker/unload":
            self.send_json(200, self.server.voice_worker.unload(), no_store=True)
            return
        if path == "/api/vocal/plan":
            payload = self.read_json()
            if payload is None:
                return
            notes = payload.get("notes") if isinstance(payload, dict) else None
            if not isinstance(notes, list):
                self.send_json(400, {"error": "缺少有效的人声音符列表。"})
                return
            phrases = build_vocal_phrase_plan(
                notes,
                tempo=float(payload.get("tempo") or 120.0),
                ppq=int(payload.get("ppq") or 480),
                voice_bank=payload.get("voice_bank"),
                root_pitch=int(payload.get("root_pitch") or 60),
                cache_dir=self.server.voice_cache_dir,
            )
            self.send_json(200, {"phrases": phrases}, no_store=True)
            return
        if path == "/api/vocal/render":
            payload = self.read_json()
            if payload is None:
                return
            notes = payload.get("notes") if isinstance(payload, dict) else None
            bank_id = payload.get("voice_bank") if isinstance(payload, dict) else None
            if not isinstance(notes, list) or not isinstance(bank_id, str):
                self.send_json(400, {"error": "请提供有效的人声音符列表与音源 ID。"})
                return
            manifest = self.server.voices.manifest(bank_id)
            if not manifest:
                self.send_json(404, {"error": "找不到所选人声音源。"})
                return
            if manifest.get("engine") != "diffsinger":
                self.send_json(422, {"error": "仅支持 DiffSinger AI 声库渲染。"})
                return
            phrase_ids = payload.get("phrase_ids")
            if phrase_ids is not None and (not isinstance(phrase_ids, list) or any(not isinstance(x, str) for x in phrase_ids)):
                self.send_json(400, {"error": "phrase_ids 参数无效。"})
                return
            try:
                phrases = render_vocal_phrases(
                    notes,
                    tempo=float(payload.get("tempo") or 120.0),
                    ppq=int(payload.get("ppq") or 480),
                    bank_manifest=manifest,
                    bank_dir=self.server.voices.root / bank_id / "files",
                    root_pitch=int(payload.get("root_pitch") or 60),
                    cache_dir=self.server.voice_cache_dir,
                    worker_url=self.server.voice_worker.base_url,
                    phrase_ids=phrase_ids,
                )
            except VoiceWorkerError as error:
                self.send_json(503, {"error": str(error)})
                return
            self.send_json(200, {"phrases": phrases, "worker": self.server.voice_worker.status_snapshot()}, no_store=True)
            return
        if path == "/api/vocal/lyrics/analyze":
            payload = self.read_json()
            if payload is None:
                return
            notes = payload.get("notes") if isinstance(payload, dict) else None
            if not isinstance(notes, list):
                self.send_json(400, {"error": "缺少有效的人声音符列表。"})
                return
            locked = payload.get("locked_phrases")
            try:
                rhyme_book = self.server.rhymes
                analysis = analyze_vocal_lyrics(
                    notes,
                    tempo=float(payload.get("tempo") or 120.0),
                    ppq=int(payload.get("ppq") or 480),
                    locked_phrases=locked if isinstance(locked, list) else None,
                    rhyme_book=rhyme_book,
                )
            except sqlite3.Error:
                analysis = analyze_vocal_lyrics(
                    notes,
                    tempo=float(payload.get("tempo") or 120.0),
                    ppq=int(payload.get("ppq") or 480),
                    locked_phrases=locked if isinstance(locked, list) else None,
                    rhyme_book=None,
                )
            self.send_json(200, analysis, no_store=True)
            return
        if path == "/api/vocal/lyrics/generate":
            payload = self.read_json()
            if payload is None:
                return
            notes = payload.get("notes") if isinstance(payload, dict) else None
            if not isinstance(notes, list):
                self.send_json(400, {"error": "缺少有效的人声音符列表。"})
                return
            locked = payload.get("locked_phrases")
            locked_set = {str(x) for x in locked} if isinstance(locked, list) else set()
            analysis = analyze_vocal_lyrics(
                notes,
                tempo=float(payload.get("tempo") or 120.0),
                ppq=int(payload.get("ppq") or 480),
                locked_phrases=list(locked_set),
                rhyme_book=None,
            )
            target_ids = payload.get("target_phrase_ids")
            if isinstance(target_ids, list) and target_ids:
                allowed = {str(x) for x in target_ids}
                for p in analysis["phrases"]:
                    if p["id"] not in allowed:
                        locked_set.add(p["id"])
            try:
                generated = generate_vocal_lyrics(
                    self.server.planner,
                    analysis["phrases"],
                    theme=str(payload.get("theme") or ""),
                    style=str(payload.get("style") or "pop"),
                    rhyme_department=str(payload.get("rhyme_department") or ""),
                    auto_sustain=bool(payload.get("auto_sustain", True)),
                    locked_ids=locked_set,
                )
            except RemotePlannerTimeout:
                self.send_json(504, {"error": "AI 填词请求超时，请重试。"})
                return
            except RemotePlannerError as error:
                self.send_json(502, {"error": str(error)})
                return
            self.send_json(200, {"generated": generated, "phrases": analysis["phrases"]}, no_store=True)
            return
        if path == "/api/vocal/lyrics/assist":
            payload = self.read_json()
            if payload is None:
                return
            notes = payload.get("notes") if isinstance(payload, dict) else None
            action = payload.get("action") if isinstance(payload, dict) else None
            phrase_id = payload.get("phrase_id") if isinstance(payload, dict) else None
            if not isinstance(notes, list) or not isinstance(action, str) or not isinstance(phrase_id, str):
                self.send_json(400, {"error": "缺少必要的歌词辅助参数。"})
                return
            try:
                analysis = analyze_vocal_lyrics(
                    notes,
                    tempo=float(payload.get("tempo") or 120.0),
                    ppq=int(payload.get("ppq") or 480),
                    rhyme_book=self.server.rhymes,
                )
            except sqlite3.Error:
                analysis = analyze_vocal_lyrics(
                    notes,
                    tempo=float(payload.get("tempo") or 120.0),
                    ppq=int(payload.get("ppq") or 480),
                    rhyme_book=None,
                )
            target = next((p for p in analysis["phrases"] if p["id"] == phrase_id), None)
            if target is None:
                self.send_json(404, {"error": "找不到目标乐句。"})
                return
            try:
                res = assist_vocal_lyric(
                    self.server.planner,
                    action,
                    target,
                    context_phrases=analysis["phrases"],
                    rhyme_book=self.server.rhymes,
                    hint=str(payload.get("hint") or ""),
                )
            except ValueError as error:
                self.send_json(400, {"error": str(error)})
                return
            except RemotePlannerTimeout:
                self.send_json(504, {"error": "AI 辅助请求超时。"})
                return
            except RemotePlannerError as error:
                self.send_json(502, {"error": str(error)})
                return
            self.send_json(200, res, no_store=True)
            return
        if path == "/api/vocal/compose-from-lyrics":
            self.compose_vocal_from_lyrics_route()
            return
        if path == "/api/vocal/recompose-phrase":
            self.recompose_vocal_phrase_route()
            return
        if path == "/api/arrange/from-vocal":
            self.arrange_from_vocal_route()
            return
        if path == "/api/vocal/envelope/auto":
            payload = self.read_json()
            if payload is None:
                return
            notes = payload.get("notes") if isinstance(payload, dict) else None
            if not isinstance(notes, list) or not notes:
                self.send_json(400, {"error": "缺少有效的人声音符列表。"})
                return
            for item in notes:
                if (
                    not isinstance(item, dict)
                    or not isinstance(item.get("id"), str)
                    or not item["id"]
                    or type(item.get("tick")) is not int
                    or type(item.get("duration")) is not int
                    or type(item.get("pitch")) is not int
                ):
                    self.send_json(400, {"error": "音符数据格式无效。"})
                    return
            style = payload.get("style", "natural")
            if not isinstance(style, str) or style not in CONTOUR_STYLES:
                self.send_json(400, {"error": "包络风格无效。"})
                return
            intensity = payload.get("intensity", 1.0)
            if (
                type(intensity) not in (int, float)
                or not math.isfinite(intensity)
                or intensity < 0.1
                or intensity > 2.0
            ):
                self.send_json(400, {"error": "包络强度必须在 0.1–2.0 之间。"})
                return
            tempo = float(payload.get("tempo") or 120.0)
            ppq = int(payload.get("ppq") or 480)
            scope = payload.get("scope", "track")
            active_note_id = payload.get("active_note_id")
            explicit_ids = payload.get("note_ids")
            target_ids: set[str] | None = None
            if isinstance(explicit_ids, list) and explicit_ids:
                target_ids = {str(x) for x in explicit_ids}
            elif scope == "note":
                if not isinstance(active_note_id, str) or not active_note_id:
                    self.send_json(400, {"error": "缺少当前选中的音符 ID。"})
                    return
                target_ids = {active_note_id}
            elif scope == "phrase":
                if not isinstance(active_note_id, str) or not active_note_id:
                    self.send_json(400, {"error": "缺少当前选中的音符 ID。"})
                    return
                phrases = segment_vocal_phrases(notes, tempo, ppq)
                phrase = next((p for p in phrases if any(n.get("id") == active_note_id for n in p["notes"])), None)
                if phrase is None:
                    self.send_json(404, {"error": "找不到所属人声乐句。"})
                    return
                target_ids = {str(n["id"]) for n in phrase["notes"]}
            elif scope != "track":
                self.send_json(400, {"error": "scope 必须是 note、phrase 或 track。"})
                return

            hint = str(payload.get("hint") or "").strip()[:200]
            if hint and style != "clean":
                try:
                    result = ai_plan_pitch_envelopes(
                        self.server.planner,
                        notes,
                        target_ids=target_ids,
                        style=style,
                        intensity=float(intensity),
                        hint=hint,
                        tempo=tempo,
                        ppq=ppq,
                    )
                except RemotePlannerTimeout:
                    self.send_json(504, {"error": "AI 包络生成请求超时。"})
                    return
                except RemotePlannerError as error:
                    self.send_json(502, {"error": str(error)})
                    return
                self.send_json(200, {**result, "mode": "ai"}, no_store=True)
                return

            envelopes = generate_track_pitch_envelopes(
                notes,
                target_ids=target_ids,
                style=style,
                intensity=float(intensity),
                tempo=tempo,
                ppq=ppq,
            )
            self.send_json(
                200,
                {"envelopes": envelopes, "style": style, "intensity": float(intensity), "mode": "local"},
                no_store=True,
            )
            return
        if path == "/api/local-midi/unload":
            try:
                data = self.server.local_midi.unload()
            except LocalMidiError as error:
                self.send_json(_local_midi_status(error), {"error": str(error)})
                return
            self.send_json(200, data, no_store=True)
            return
        if path == "/api/projects/import-midi":
            self.import_midi(url.query)
            return
        if path == "/api/projects":
            payload = self.read_json()
            if payload is None:
                return
            if not isinstance(payload, dict):
                self.send_json(400, {"error": "项目数据必须是 JSON 对象。"}); return
            title = payload.get("title", "未命名 MIDI 项目")
            if (not isinstance(title, str) or len(title) > 100
                    or re.search(r"[\x00-\x1f\x7f\ud800-\udfff]", title)):
                self.send_json(400, {"error": "项目名称必须是 100 字以内的有效文本。"}); return
            lyrics_draft = None
            if "lyrics_draft" in payload and payload["lyrics_draft"] is not None:
                try:
                    lyrics_draft = normalize_lyrics_draft(payload["lyrics_draft"])
                except ValueError as error:
                    self.send_json(400, {"error": str(error)}); return
            self.send_json(201, {"project": asdict(self.server.store.create(title, lyrics_draft=lyrics_draft))})
            return
        parts = path.split("/")
        if len(parts) == 6 and parts[1:3] == ["api", "projects"] and parts[4] == "lyrics-draft" and parts[5] == "assist":
            self.assist_lyrics_draft_route(parts[3])
            return
        if len(parts) == 5 and parts[1:3] == ["api", "projects"] and parts[4] == "sessions":
            project_id = parts[3]
            if self.server.store.get(project_id) is None:
                self.send_json(404, {"error": "项目不存在。"})
                return
            title = self.read_session_title(allow_empty=True)
            if title is not None:
                try:
                    session = self.server.store.create_session(project_id, title)
                except ProjectNotFound as error:
                    self.send_json(404, {"error": str(error)})
                    return
                self.send_json(201, {"session": asdict(session)})
            return
        if path.startswith("/api/projects/") and path.endswith("/manual"):
            project_id = path.split("/")[3]
            if self.server.store.get(project_id) is None:
                self.send_error(404); return
            payload = self.read_json(MAX_MANUAL_REQUEST_BYTES)
            if payload is None:
                return
            if not isinstance(payload, dict) or not isinstance(payload.get("plan"), dict) or not isinstance(payload.get("score"), dict):
                self.send_json(400, {"error": "手动编辑数据无效。"}); return
            expected_version = payload.get("expected_version")
            if type(expected_version) is not int or expected_version < 0:
                self.send_json(400, {"error": "保存时必须提供当前乐谱版本号；未保存过的项目使用 0。"})
                return
            try:
                validate_plan(payload["plan"], editable=True)
                validate_score(payload["plan"], payload["score"])
                plan = _plan_from_dict(payload["plan"])
                score = _score_from_dict(payload["score"])
                midi = encode_midi(plan, score)
                version = self.server.store.save_version(project_id, "用户手动编辑 MIDI", payload["plan"], payload["score"], midi,
                                                         expected_version=expected_version)
            except ProjectNotFound as error:
                self.send_json(404, {"error": str(error)})
                return
            except ScoreVersionChanged as error:
                self.send_json(409, {"error": str(error), "latest_version": error.latest_version})
                return
            except (ValueError, KeyError, TypeError) as error:
                self.send_json(422, {"error": f"手动编辑数据未通过校验：{error}"}); return
            self.send_json(201, {"project_id": project_id, "version": version, "type": "manual"})
            return
        if len(parts) == 5 and parts[1:3] == ["api", "projects"] and parts[4] == "infill":
            self.infill_project(parts[3])
            return
        if len(parts) != 5 or parts[1:3] != ["api", "projects"] or parts[4] != "messages":
            self.send_error(404)
            return

        project_id = parts[3]
        if self.server.store.get(project_id) is None: self.send_error(404); return
        payload = self.read_json(MAX_MANUAL_REQUEST_BYTES)
        if payload is None:
            return
        if not isinstance(payload, dict):
            self.send_json(400, {"error": "请求数据必须是 JSON 对象。"}); return
        text = payload.get("text")
        if (not isinstance(text, str) or not text.strip() or len(text) > MAX_PROMPT_LENGTH
                or re.search(r"[\ud800-\udfff]", text)):
            self.send_json(400, {"error": f"请输入 1–{MAX_PROMPT_LENGTH} 字的修改要求。"}); return
        session_id = payload.get("session_id", project_id)
        if not isinstance(session_id, str) or self.server.store.session(project_id, session_id) is None:
            self.send_json(404, {"error": "会话不存在。"})
            return
        has_draft = "draft" in payload
        commit = payload.get("commit", not has_draft)
        if type(commit) is not bool:
            self.send_json(400, {"error": "commit 参数必须是布尔值。"})
            return
        draft_mode = has_draft or not commit
        planner = self.server.planner
        if not planner.api_key:
            self.send_json(503, {"error": "请先在远程模型设置中配置 Base URL 和 API Key。"})
            return
        # Even the shortest serialized message occupies more than 25 characters.
        current, history, revision = self.server.store.context(project_id, session_id, planner.context_limit // 25)
        if has_draft:
            raw_draft = payload["draft"]
            if raw_draft is None:
                base_current = None
            elif isinstance(raw_draft, dict) and isinstance(raw_draft.get("plan"), dict) and isinstance(raw_draft.get("score"), dict):
                try:
                    validate_plan(raw_draft["plan"], editable=True)
                    validate_score(raw_draft["plan"], raw_draft["score"])
                except (EditError, ValueError, KeyError, TypeError) as error:
                    self.send_json(422, {"error": f"乐谱草稿数据未通过校验：{error}"})
                    return
                base_current = {"plan": raw_draft["plan"], "score": raw_draft["score"]}
            else:
                self.send_json(400, {"error": "乐谱草稿数据无效。"})
                return
        else:
            if "version" in payload:
                version = payload["version"]
                if type(version) is not int or version < 0:
                    self.send_json(400, {"error": "乐谱版本号无效。"})
                    return
                if commit and version != revision.version:
                    self.send_json(409, {"error": "请打开最新乐谱版本，再发送给助手。"})
                    return
            base_current = current
        planner_current = base_current
        if "timeline_range" in payload:
            selection = payload["timeline_range"]
            fields = ("start_tick", "end_tick") if draft_mode else ("start_tick", "end_tick", "version")
            if (not isinstance(selection, dict) or any(type(selection.get(field)) is not int for field in fields)
                    or ("version" in selection and type(selection["version"]) is not int)):
                self.send_json(400, {"error": "时间选区数据无效。"})
                return
            if not draft_mode and (not base_current or selection["version"] != revision.version):
                self.send_json(409, {"error": "请打开最新版本并重新选择时间段，再发送给助手。"})
                return
            start, end = selection["start_tick"], selection["end_tick"]
            if not base_current or not 0 <= start < end <= base_current["score"]["length_ticks"]:
                self.send_json(422, {"error": "时间选区超出乐谱范围，或起止位置相同。"})
                return
            planner_current = {**base_current, "timeline_range": {"start_tick": start, "end_tick": end}}
        active_track = payload.get("active_track")
        if active_track is not None and not isinstance(active_track, str):
            self.send_json(400, {"error": "active_track 参数无效。"})
            return
        voice_banks_list = self.server.voices.list()
        lyrics_draft = self.server.store.get_lyrics_draft(project_id)
        assistant_context = _build_assistant_context(
            base_current,
            active_track=active_track,
            voice_banks=voice_banks_list,
            rhyme_book=self.server.rhymes,
            lyrics_draft=lyrics_draft,
        )
        local_client = self.server.local_midi
        local_midi_info = {
            "enabled": local_client.enabled and local_client.use_for_generate,
            "fallback_to_arrange": local_client.fallback_to_arrange,
            "max_infill_bars": 16,
            "supports_remix": True,
        }
        try:
            try:
                response = planner.plan(
                    text,
                    planner_current,
                    history,
                    local_midi_info=local_midi_info,
                    assistant_context=assistant_context or None,
                )
            except TypeError:
                response = planner.plan(text, planner_current, history, local_midi_info=local_midi_info)
        except ContextLimitExceeded as error:
            self.send_json(422, {"error": str(error)})
            return
        except RemotePlannerTimeout as error:
            self.send_json(504, {"error": str(error)})
            return
        except RemotePlannerError as error:
            self.send_json(502, {"error": str(error)})
            return
        if response["type"] in ("question", "reply"):
            reply_text = response["question"] if response["type"] == "question" else response["reply"]
            try:
                self.server.store.save_question(
                    project_id,
                    text,
                    reply_text,
                    session_id=session_id,
                    expected=revision,
                    check_version=not draft_mode,
                )
            except ProjectNotFound as error:
                self.send_json(404, {"error": str(error)})
                return
            except ConversationChanged as error:
                self.send_json(409, {"error": str(error)})
                return
            if response["type"] == "question":
                self.send_json(200, {"project_id": project_id, "session_id": session_id, "type": "question", "question": reply_text})
            else:
                self.send_json(200, {"project_id": project_id, "session_id": session_id, "type": "reply", "reply": reply_text})
            return
        composer = ScoreComposer(local_client)
        executed_operations: list[dict] = []
        try:
            operations = response.get("operations", [])
            if len(operations) > MAX_OPERATIONS:
                raise EditError("编辑操作数量超过限制。")
            if response["type"] == "generate":
                plan_data = response["plan"]
                validate_plan(plan_data)
                plan_obj = _plan_from_dict(plan_data)
                score_data = composer.generate(
                    plan_obj,
                    response.get("seed_melody"),
                    response.get("generation_options"),
                )
                operations = []
            elif base_current:
                plan_data, score_data = base_current["plan"], base_current["score"]
            else:
                plan_data = {"tempo": 90, "key": "C", "mode": "major", "meter": [4, 4], "bars": 8, "style": "pop", "tracks": ["piano", "bass", "melody", "drums"], "warnings": []}
                # Apply the initial plan before generating its notes.
                initial_count = 0
                for operation in operations:
                    if not isinstance(operation, dict) or operation.get("type") != "update_plan":
                        break
                    initial_count += 1
                plan_data, _ = apply_edits(plan_data, {}, operations[:initial_count])
                remaining_ops = operations[initial_count:]
                if remaining_ops and isinstance(remaining_ops[0], dict) and remaining_ops[0].get("type") == "compose_vocal_from_lyrics":
                    score_data = {}
                else:
                    score_data = composer.generate(_plan_from_dict(plan_data))
                operations = remaining_ops
            executed_operations = list(operations)
            plan_data, score_data = apply_edits(
                plan_data,
                score_data,
                operations,
                composer=composer,
                timeline_range=planner_current.get("timeline_range") if planner_current else None,
                voice_banks=voice_banks_list,
                planner=planner,
                lyrics_draft=lyrics_draft,
            )
            if composer.fallback_warnings:
                existing_warnings = list(plan_data.get("warnings", []))
                for warning in composer.fallback_warnings:
                    if warning not in existing_warnings:
                        existing_warnings.append(warning)
                plan_data = {**plan_data, "warnings": existing_warnings}
            validate_score(plan_data, score_data)
            plan = _plan_from_dict(plan_data)
            score = _score_from_dict(score_data)
            midi = encode_midi(plan, score)
        except LocalMidiError as error:
            self.send_json(local_midi_status(error), {"error": str(error)})
            return
        except (EditError, ValueError, KeyError, TypeError) as error:
            self.send_json(422, {"error": f"模型生成结果未通过校验：{error}"})
            return
        meta = composer.metadata(executed_operations, custom_summary=response.get("summary"))
        if not commit:
            try:
                self.server.store.save_draft_turn(
                    project_id,
                    text,
                    {"applied": True, "plan": plan_data, **meta},
                    session_id=session_id,
                    expected=revision,
                )
            except ProjectNotFound as error:
                self.send_json(404, {"error": str(error)})
                return
            except ConversationChanged as error:
                self.send_json(409, {"error": str(error)})
                return
            self.send_json(200, {
                "project_id": project_id, "session_id": session_id,
                "type": response["type"], "committed": False,
                "plan": plan_data, "score": score_data, **meta,
            })
            return
        try:
            version = self.server.store.save_version(
                project_id,
                text,
                plan_data,
                score_data,
                midi,
                session_id=session_id,
                expected=revision,
                reply_meta=meta,
            )
        except ProjectNotFound as error:
            self.send_json(404, {"error": str(error)})
            return
        except ConversationChanged as error:
            self.send_json(409, {"error": str(error)})
            return
        self.send_json(201, {
            "project_id": project_id, "session_id": session_id, "version": version,
            "type": response["type"], "committed": True, **meta,
        })

    def do_PUT(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/settings/remote-model":
            self.update_remote_model()
            return
        if path == "/api/settings/local-midi":
            self.update_local_midi()
            return
        if path == "/api/settings/instruments":
            self.update_instrument_preferences()
            return
        parts = path.split("/")
        if len(parts) == 5 and parts[1:3] == ["api", "projects"] and parts[4] == "lyrics-draft":
            project_id = parts[3]
            if self.server.store.get(project_id) is None:
                self.send_json(404, {"error": "项目不存在。"})
                return
            payload = self.read_json()
            if payload is None:
                return
            try:
                draft = self.server.store.update_lyrics_draft(project_id, payload)
            except ValueError as error:
                self.send_json(400, {"error": str(error)})
                return
            except sqlite3.Error:
                self.send_json(500, {"error": "无法保存词稿。"})
                return
            if draft is None:
                self.send_json(404, {"error": "项目不存在。"})
                return
            analysis = self._safe_analyze_lyrics_draft(draft["raw_text"])
            self.send_json(200, {"project_id": project_id, "lyrics_draft": draft, "analysis": analysis}, no_store=True)
            return
        if len(parts) == 6 and parts[1:3] == ["api", "projects"] and parts[4] == "sessions":
            title = self.read_session_title()
            if title is None:
                return
            session = self.server.store.rename_session(parts[3], parts[5], title)
            if session is None:
                self.send_json(404, {"error": "会话不存在。"})
            else:
                self.send_json(200, {"session": asdict(session)})
            return
        if not path.startswith("/api/projects/") or path.count("/") != 3:
            self.send_error(404)
            return
        project_id = path.split("/")[3]
        if self.server.store.get(project_id) is None:
            self.send_error(404)
            return
        payload = self.read_json()
        if payload is None:
            return
        if (not isinstance(payload, dict) or not isinstance(payload.get("title"), str)
                or len(payload["title"]) > 100
                or re.search(r"[\x00-\x1f\x7f\ud800-\udfff]", payload["title"])):
            self.send_json(400, {"error": "项目名称必须是 100 字以内的有效文本。"})
            return
        project = self.server.store.update(project_id, payload["title"])
        if project is None:
            self.send_json(404, {"error": "项目不存在。"})
            return
        self.send_json(200, {"project": asdict(project)})

    def do_DELETE(self) -> None:
        parts = urlsplit(self.path).path.split("/")
        if len(parts) == 4 and parts[1:3] == ["api", "voices"] and parts[3]:
            if not self.server.voices.delete(parts[3]):
                self.send_json(404, {"error": "找不到此人声音源。"})
                return
            self.send_json(200, {"deleted": True})
            return
        if len(parts) != 4 or parts[1:3] != ["api", "projects"] or not parts[3]:
            self.send_json(404, {"error": "删除接口不存在。"})
            return
        try:
            deleted = self.server.store.delete(parts[3])
        except sqlite3.Error:
            self.send_json(500, {"error": "无法删除项目，请重试。"})
            return
        if not deleted:
            self.send_json(404, {"error": "项目不存在。"})
            return
        self.send_json(200, {"deleted": True})

    def _safe_analyze_lyrics_draft(self, raw_text: str) -> dict:
        try:
            return analyze_lyrics_draft(raw_text, rhyme_book=self.server.rhymes)
        except sqlite3.Error:
            return analyze_lyrics_draft(raw_text, rhyme_book=None)

    def assist_lyrics_draft_route(self, project_id: str) -> None:
        if self.server.store.get(project_id) is None:
            self.send_json(404, {"error": "项目不存在。"})
            return
        payload = self.read_json()
        if payload is None:
            return
        if not isinstance(payload, dict):
            self.send_json(400, {"error": "请求数据必须是 JSON 对象。"})
            return
        action = str(payload.get("action") or "generate").strip()
        if action not in {"generate", "continue", "polish"}:
            self.send_json(400, {"error": "action 必须是 generate、continue 或 polish。"})
            return
        planner = self.server.planner
        if not planner.api_key:
            self.send_json(503, {"error": "请先在远程模型设置中配置 Base URL 和 API Key。"})
            return
        try:
            res = assist_lyrics_draft(
                planner,
                action=action,
                raw_text=str(payload.get("raw_text") or ""),
                theme=str(payload.get("theme") or ""),
                style=str(payload.get("style") or "pop"),
                rhyme_department=str(payload.get("rhyme_department") or ""),
                hint=str(payload.get("hint") or ""),
                rhyme_book=self.server.rhymes,
            )
        except ValueError as error:
            self.send_json(400, {"error": str(error)})
            return
        except RemotePlannerTimeout:
            self.send_json(504, {"error": "AI 写词请求超时，请重试。"})
            return
        except RemotePlannerError as error:
            self.send_json(502, {"error": str(error)})
            return
        self.send_json(200, res, no_store=True)

    def compose_vocal_from_lyrics_route(self) -> None:
        payload = self.read_json(MAX_MANUAL_REQUEST_BYTES)
        if payload is None:
            return
        if not isinstance(payload, dict):
            self.send_json(400, {"error": "请求数据必须是 JSON 对象。"})
            return
        project_id = payload.get("project_id")
        if project_id is not None:
            if not isinstance(project_id, str) or self.server.store.get(project_id) is None:
                self.send_json(404, {"error": "项目不存在。"})
                return
        lyrics_text = payload.get("lyrics_text")
        if lyrics_text is None and project_id:
            saved_draft = self.server.store.get_lyrics_draft(project_id)
            lyrics_text = (saved_draft or default_lyrics_draft())["raw_text"]
        if not isinstance(lyrics_text, str) or not lyrics_text.strip():
            self.send_json(400, {"error": "请先输入至少一句歌词。"})
            return
        commit = payload.get("commit", False)
        if type(commit) is not bool:
            self.send_json(400, {"error": "commit 参数必须是布尔值。"})
            return
        expected_version = payload.get("expected_version", 0)
        if commit and (not project_id or type(expected_version) is not int or expected_version < 0):
            self.send_json(400, {"error": "保存版本时必须提供有效的 project_id 与 expected_version。"})
            return

        base_plan = None
        base_score = None
        raw_draft = payload.get("draft")
        if isinstance(raw_draft, dict) and isinstance(raw_draft.get("plan"), dict) and isinstance(raw_draft.get("score"), dict):
            try:
                validate_plan(raw_draft["plan"], editable=True)
                validate_score(raw_draft["plan"], raw_draft["score"])
            except (EditError, ValueError, KeyError, TypeError) as error:
                self.send_json(422, {"error": f"乐谱草稿未通过校验：{error}"})
                return
            base_plan, base_score = raw_draft["plan"], raw_draft["score"]
        elif raw_draft is None and project_id and "draft" not in payload:
            detail = self.server.store.detail(project_id)
            if detail and detail.get("latest_version"):
                base_plan = detail["latest_version"]["plan"]
                base_score = detail["latest_version"]["score"]

        if payload.get("save_draft") and project_id:
            try:
                current_draft = self.server.store.get_lyrics_draft(project_id) or default_lyrics_draft()
                self.server.store.update_lyrics_draft(project_id, {**current_draft, "raw_text": lyrics_text})
            except (ValueError, sqlite3.Error):
                pass

        try:
            result = compose_vocal_from_lyrics(
                lyrics_text,
                plan=base_plan,
                existing_score=base_score,
                planner=self.server.planner,
                compose_mode=str(payload.get("compose_mode") or "ai"),
                tempo=payload.get("tempo"),
                key=payload.get("key"),
                scale_mode=payload.get("mode"),
                meter=payload.get("meter"),
                style=payload.get("style"),
                vocal_range=str(payload.get("vocal_range") or "female"),
                feel=str(payload.get("feel") or "lyrical"),
                voice_bank=payload.get("voice_bank"),
                target_track_role=payload.get("target_track"),
                hint=str(payload.get("hint") or ""),
            )
        except (EditError, ValueError, KeyError, TypeError) as error:
            self.send_json(422, {"error": f"词生曲生成失败：{error}"})
            return

        if not commit:
            self.send_json(200, {**result, "committed": False}, no_store=True)
            return
        try:
            plan_obj = _plan_from_dict(result["plan"])
            score_obj = _score_from_dict(result["score"])
            midi = encode_midi(plan_obj, score_obj)
            version = self.server.store.save_version(
                project_id,
                "词生曲生成人声轨",
                result["plan"],
                result["score"],
                midi,
                expected_version=expected_version,
            )
        except ProjectNotFound as error:
            self.send_json(404, {"error": str(error)})
            return
        except ScoreVersionChanged as error:
            self.send_json(409, {"error": str(error), "latest_version": error.latest_version})
            return
        self.send_json(201, {**result, "committed": True, "version": version}, no_store=True)

    def recompose_vocal_phrase_route(self) -> None:
        payload = self.read_json(MAX_MANUAL_REQUEST_BYTES)
        if payload is None:
            return
        if not isinstance(payload, dict) or not isinstance(payload.get("plan"), dict) or not isinstance(payload.get("score"), dict):
            self.send_json(400, {"error": "请提供有效的 plan 和 score。"})
            return
        track_role = payload.get("track_role")
        if not isinstance(track_role, str) or not track_role:
            self.send_json(400, {"error": "请提供有效的人声轨道 track_role。"})
            return
        try:
            validate_plan(payload["plan"], editable=True)
            validate_score(payload["plan"], payload["score"])
            raw_idx = payload.get("phrase_index")
            if raw_idx is not None and type(raw_idx) is not int:
                raise ValueError("phrase_index 必须是整数。")
            raw_seed = payload.get("variant_seed", 1)
            if type(raw_seed) is not int:
                raise ValueError("variant_seed 必须是整数。")
            result = recompose_vocal_phrase(
                payload["plan"],
                payload["score"],
                track_role=track_role,
                phrase_id=payload.get("phrase_id") if isinstance(payload.get("phrase_id"), str) else None,
                phrase_index=raw_idx,
                hint=str(payload.get("hint") or ""),
                compose_mode=str(payload.get("compose_mode") or "ai"),
                vocal_range=str(payload.get("vocal_range") or "auto"),
                feel=str(payload.get("feel") or "lyrical"),
                variant_seed=raw_seed,
                planner=self.server.planner,
            )
        except (EditError, ValueError, KeyError, TypeError) as error:
            self.send_json(422, {"error": f"单句重谱失败：{error}"})
            return
        self.send_json(200, result, no_store=True)

    def arrange_from_vocal_route(self) -> None:
        payload = self.read_json(MAX_MANUAL_REQUEST_BYTES)
        if payload is None:
            return
        if not isinstance(payload, dict):
            self.send_json(400, {"error": "请求数据必须是 JSON 对象。"})
            return
        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt.strip()) > 500:
            self.send_json(400, {"error": "请输入 1–500 字的编曲风格提示词。"})
            return
        project_id = payload.get("project_id")
        if project_id is not None:
            if not isinstance(project_id, str) or self.server.store.get(project_id) is None:
                self.send_json(404, {"error": "项目不存在。"})
                return
        commit = payload.get("commit", False)
        if type(commit) is not bool:
            self.send_json(400, {"error": "commit 参数必须是布尔值。"})
            return
        expected_version = payload.get("expected_version", 0)
        if commit and (not project_id or type(expected_version) is not int or expected_version < 0):
            self.send_json(400, {"error": "保存版本时必须提供有效的 project_id 与 expected_version。"})
            return
        replace_existing = payload.get("replace_existing", True)
        if type(replace_existing) is not bool:
            self.send_json(400, {"error": "replace_existing 必须是布尔值。"})
            return
        tracks_override = payload.get("tracks_override")
        if tracks_override is not None and (
            not isinstance(tracks_override, list) or any(not isinstance(item, str) for item in tracks_override)
        ):
            self.send_json(400, {"error": "tracks_override 必须是乐器 ID 列表。"})
            return

        base_plan = None
        base_score = None
        raw_draft = payload.get("draft")
        if isinstance(raw_draft, dict) and isinstance(raw_draft.get("plan"), dict) and isinstance(raw_draft.get("score"), dict):
            try:
                validate_plan(raw_draft["plan"], editable=True)
                validate_score(raw_draft["plan"], raw_draft["score"])
            except (EditError, ValueError, KeyError, TypeError) as error:
                self.send_json(422, {"error": f"乐谱草稿未通过校验：{error}"})
                return
            base_plan, base_score = raw_draft["plan"], raw_draft["score"]
        elif project_id:
            detail = self.server.store.detail(project_id)
            if detail and detail.get("latest_version"):
                base_plan = detail["latest_version"]["plan"]
                base_score = detail["latest_version"]["score"]
        if base_plan is None or base_score is None:
            self.send_json(422, {"error": "请先生成或录入人声轨后再进行围绕人声编曲。"})
            return

        lyrics_draft = self.server.store.get_lyrics_draft(project_id) if project_id else None
        composer = ScoreComposer(self.server.local_midi)
        try:
            result = arrange_from_vocal(
                base_plan,
                base_score,
                prompt=prompt,
                vocal_track_role=payload.get("vocal_track") if isinstance(payload.get("vocal_track"), str) else None,
                tracks_override=tracks_override,
                replace_existing_accompaniment=replace_existing,
                lyrics_draft=lyrics_draft,
                planner=self.server.planner,
                composer=composer,
            )
        except LocalMidiError as error:
            self.send_json(local_midi_status(error), {"error": str(error)})
            return
        except (EditError, ValueError, KeyError, TypeError) as error:
            self.send_json(422, {"error": f"围绕人声编曲失败：{error}"})
            return

        if not commit:
            self.send_json(200, {**result, "committed": False}, no_store=True)
            return
        try:
            midi = encode_midi(_plan_from_dict(result["plan"]), _score_from_dict(result["score"]))
            version = self.server.store.save_version(
                project_id,
                f"为人声生成编曲：{prompt.strip()[:40]}",
                result["plan"],
                result["score"],
                midi,
                expected_version=expected_version,
            )
        except ProjectNotFound as error:
            self.send_json(404, {"error": str(error)})
            return
        except ScoreVersionChanged as error:
            self.send_json(409, {"error": str(error), "latest_version": error.latest_version})
            return
        self.send_json(201, {**result, "committed": True, "version": version}, no_store=True)

    def read_session_title(self, *, allow_empty: bool = False) -> str | None:
        payload = self.read_json()
        if payload is None:
            return None
        title = payload.get("title", "") if isinstance(payload, dict) else None
        if isinstance(title, str):
            title = title.strip()
            if (allow_empty or title) and len(title) <= MAX_SESSION_TITLE_LENGTH and not re.search(r"[\ud800-\udfff]", title):
                return title
        self.send_json(400, {"error": f"会话名称必须是 1–{MAX_SESSION_TITLE_LENGTH} 字的有效文本。"})
        return None

    def update_remote_model(self) -> None:
        payload = self.read_json()
        if payload is None:
            return
        if not isinstance(payload, dict):
            self.send_json(400, {"error": "远程模型配置必须是 JSON 对象。"})
            return
        try:
            planner = self.server.update_planner(payload)
        except ValueError as error:
            self.send_json(400, {"error": str(error)})
            return
        except sqlite3.Error:
            self.send_json(500, {"error": "无法保存远程模型配置。"})
            return
        self.send_remote_model(planner)

    def send_remote_model(self, planner: RemotePlanner) -> None:
        self.send_json(200, {**planner.public_config(), "max_tokens_locked": self.server.max_tokens_locked}, no_store=True)

    def update_local_midi(self) -> None:
        payload = self.read_json()
        if payload is None:
            return
        if not isinstance(payload, dict):
            self.send_json(400, {"error": "本地 MIDI-GPT 配置必须是 JSON 对象。"})
            return
        try:
            client = self.server.update_local_midi(payload)
        except ValueError as error:
            self.send_json(400, {"error": str(error)})
            return
        except sqlite3.Error:
            self.send_json(500, {"error": "无法保存本地 MIDI-GPT 配置。"})
            return
        self.send_json(200, client.config(), no_store=True)

    def update_instrument_preferences(self) -> None:
        payload = self.read_json()
        if payload is None:
            return
        if not isinstance(payload, dict):
            self.send_json(400, {"error": "乐器偏好设置必须是 JSON 对象。"})
            return
        try:
            prefs = self.server.update_instrument_preferences(payload)
        except ValueError as error:
            self.send_json(400, {"error": str(error)})
            return
        except sqlite3.Error:
            self.send_json(500, {"error": "无法保存乐器偏好设置。"})
            return
        self.send_json(200, {"preferences": prefs}, no_store=True)

    def infill_project(self, project_id: str) -> None:
        if self.server.store.get(project_id) is None:
            self.send_json(404, {"error": "项目不存在。"})
            return
        payload = self.read_json(MAX_MANUAL_REQUEST_BYTES)
        if payload is None:
            return
        if not isinstance(payload, dict):
            self.send_json(400, {"error": "选区重绘数据无效。"})
            return
        has_draft = "draft" in payload
        commit = payload.get("commit", not has_draft)
        if type(commit) is not bool:
            self.send_json(400, {"error": "commit 参数必须是布尔值。"})
            return

        expected_version = payload.get("expected_version")
        if has_draft:
            raw_draft = payload["draft"]
            if not isinstance(raw_draft, dict) or not isinstance(raw_draft.get("plan"), dict) or not isinstance(raw_draft.get("score"), dict):
                self.send_json(400, {"error": "选区重绘草稿数据无效。"})
                return
            try:
                validate_plan(raw_draft["plan"], editable=True)
                validate_score(raw_draft["plan"], raw_draft["score"])
            except (EditError, ValueError, KeyError, TypeError) as error:
                self.send_json(422, {"error": f"选区重绘草稿未通过校验：{error}"})
                return
            plan_data = raw_draft["plan"]
            score_data = raw_draft["score"]
            if commit and (type(expected_version) is not int or expected_version < 0):
                self.send_json(400, {"error": "局部重绘保存时必须提供当前乐谱版本号。"})
                return
        else:
            if commit and (type(expected_version) is not int or expected_version < 1):
                self.send_json(400, {"error": "局部重绘必须提供当前乐谱版本号。"})
                return
            detail = self.server.store.detail(project_id)
            if detail is None:
                self.send_json(404, {"error": "项目不存在。"})
                return
            latest = detail.get("latest_version")
            if not latest:
                self.send_json(422, {"error": "项目尚未生成乐谱，无法局部重绘。"})
                return
            latest_no = latest["version_no"]
            if commit and latest_no != expected_version:
                self.send_json(409, {"error": f"乐谱已更新至版本 {latest_no}，当前草稿未保存。", "latest_version": latest_no})
                return
            plan_data = latest["plan"]
            score_data = latest["score"]

        allow_vocal_overwrite = payload.get("allow_vocal_overwrite", False)
        if type(allow_vocal_overwrite) is not bool:
            self.send_json(422, {"error": "allow_vocal_overwrite 必须是布尔值。"})
            return
        raw_options = payload.get("options", {})
        if not isinstance(raw_options, dict):
            self.send_json(422, {"error": "重绘参数格式无效。"})
            return
        try:
            options = validate_generation_options(raw_options, allowed_keys={"density", "temperature", "seed"})
            new_score, (b1, b2) = self.server.local_midi.infill_score(
                plan_data,
                score_data,
                timeline_range=payload.get("timeline_range"),
                target_tracks=payload.get("target_tracks"),
                allow_vocal_overwrite=allow_vocal_overwrite,
                options=options,
            )
            validate_plan(plan_data, editable=True)
            validate_score(plan_data, new_score)
            plan = _plan_from_dict(plan_data)
            score = _score_from_dict(new_score)
            midi = encode_midi(plan, score)
        except LocalMidiError as error:
            self.send_json(local_midi_status(error), {"error": str(error)})
            return
        except (EditError, ValueError, KeyError, TypeError) as error:
            self.send_json(422, {"error": f"局部重绘结果未通过校验：{error}"})
            return

        target_tracks = payload["target_tracks"]
        if not commit:
            self.send_json(
                200,
                {
                    "project_id": project_id,
                    "type": "infill",
                    "committed": False,
                    "plan": plan_data,
                    "score": new_score,
                    "bars": [b1, b2],
                    "tracks": target_tracks,
                },
            )
            return
        bar_label = f"第 {b1} 小节" if b1 == b2 else f"第 {b1}–{b2} 小节"
        request_label = f"局部重绘{bar_label}（{'、'.join(target_tracks)}）"
        try:
            version = self.server.store.save_version(
                project_id,
                request_label,
                plan_data,
                new_score,
                midi,
                expected_version=expected_version,
            )
        except ProjectNotFound as error:
            self.send_json(404, {"error": str(error)})
            return
        except ScoreVersionChanged as error:
            self.send_json(409, {"error": str(error), "latest_version": error.latest_version})
            return
        self.send_json(
            201,
            {
                "project_id": project_id,
                "version": version,
                "type": "infill",
                "committed": True,
                "bars": [b1, b2],
                "tracks": target_tracks,
            },
        )

    def rhyme_unavailable(self) -> None:
        self.send_json(503, {"error": "韵书暂不可用，请运行 scripts/fetch_xinyun.py 导入或重建数据。"})

    def query_rhyme(self, path: str, query: dict) -> None:
        book = self.server.rhymes
        try:
            if path == "/api/rhyme/departments":
                self.send_json(200, {"source": book.source(), "departments": book.departments()})
            elif path == "/api/rhyme/character":
                char = query.get("char", [""])[0].strip()
                if not HAN.fullmatch(char):
                    self.send_json(400, {"error": "请输入一个汉字。"})
                    return
                self.send_json(200, {"char": char, "entries": book.entries(char=char)})
            elif (match := re.fullmatch(r"/api/rhyme/department/(\d{2})", path)):
                rhyme_id = match[1]
                department = next((item for item in book.departments() if item["id"] == rhyme_id), None)
                if department is None:
                    self.send_json(404, {"error": "找不到该韵部。"})
                    return
                self.send_json(200, {"department": department, "entries": book.entries(rhyme_id=rhyme_id)})
            else:
                self.send_json(404, {"error": "找不到该韵书接口。"})
        except sqlite3.Error:
            self.rhyme_unavailable()

    def import_voice(self, query: str) -> None:
        content_type = self.headers.get_content_type()
        if content_type not in ("application/zip", "application/x-musiccraft-voice-folder"):
            self.send_json(415, {"error": "请选择 DiffSinger 声库文件夹或 ZIP。"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if not 0 < length <= MAX_VOICE_BYTES:
            self.send_json(413 if length > MAX_VOICE_BYTES else 400, {"error": "音源上传大小无效（最大 256 MiB）。"})
            return
        name = parse_qs(query).get("name", [""])[0]
        try:
            bank = self.server.voices.import_bank(self.rfile, length, name, content_type == "application/zip")
        except (ValueError, OSError, zipfile.BadZipFile, RuntimeError, NotImplementedError, RecursionError) as error:
            self.close_connection = True
            self.send_json(422, {"error": f"无法导入音源：{error}"})
            return
        self.send_json(201, {"id": bank})

    def import_midi(self, query: str) -> None:
        if self.headers.get_content_type() != "audio/midi":
            self.send_json(415, {"error": "请以 audio/midi 格式提交 MIDI 文件。"})
            return
        data = self.read_body(MAX_REQUEST_BYTES)
        if data is None:
            return
        title = parse_qs(query).get("title", [""])[0]
        title = re.sub(r'[\x00-\x1f\x7f]', "", title).strip() or "导入的 MIDI 项目"
        try:
            plan, score = decode_midi(data)
            midi = encode_midi(plan, score)
        except ValueError as error:
            self.send_json(422, {"error": str(error)})
            return
        try:
            project = self.server.store.create_import(title, asdict(plan), asdict(score), midi)
        except sqlite3.Error:
            self.send_json(500, {"error": "无法保存导入的 MIDI 项目。"})
            return
        self.send_json(201, {"project": asdict(project), "version": 1})

    def read_body(self, maximum: int) -> bytes | None:
        try: length = int(self.headers.get("Content-Length", "0"))
        except ValueError: length = 0
        if not 0 < length <= maximum:
            self.send_json(413 if length > maximum else 400, {"error": "请求大小无效。"})
            return None
        body = self.rfile.read(length)
        if len(body) != length:
            self.send_json(400, {"error": "请求内容不完整。"})
            return None
        return body

    def read_json(self, maximum: int = MAX_REQUEST_BYTES) -> dict | None:
        body = self.read_body(maximum)
        if body is None:
            return None
        try:
            value = json.loads(body.decode("utf-8"))
            if value is None:
                raise ValueError("null body")
            return value
        except (UnicodeDecodeError, ValueError, RecursionError):
            self.send_json(400, {"error": "请求必须是有效的 UTF-8 JSON。"}); return None


def _build_assistant_context(
    current: dict | None,
    *,
    active_track: str | None = None,
    voice_banks: list[dict] | None = None,
    rhyme_book: RhymeBook | None = None,
    lyrics_draft: dict | None = None,
) -> dict:
    ctx: dict = {}
    tracks = (current or {}).get("score", {}).get("tracks", []) if isinstance(current, dict) else []
    if active_track and any(t.get("role") == active_track for t in tracks):
        ctx["active_track"] = active_track
    if voice_banks:
        ctx["voice_banks"] = [
            {
                "id": bank["id"],
                "name": bank["name"],
                "engine": "diffsinger",
                "languages": bank.get("languages") or [],
            }
            for bank in voice_banks
        ]
    has_draft = isinstance(lyrics_draft, dict) and bool(str(lyrics_draft.get("raw_text") or "").strip())
    if has_draft:
        raw_text = str(lyrics_draft["raw_text"])
        try:
            draft_analysis = analyze_lyrics_draft(raw_text, rhyme_book=None)
        except Exception:
            draft_analysis = {"sections": [], "total_lines": 0, "total_chars": 0}
        ctx["lyrics_draft"] = {
            "has_draft": True,
            "sections": [sec["label"] for sec in draft_analysis.get("sections", [])],
            "line_count": draft_analysis.get("total_lines", 0),
            "char_count": draft_analysis.get("total_chars", 0),
            "theme": lyrics_draft.get("theme") or "",
            "style_hint": lyrics_draft.get("style_hint") or "",
            "rhyme_scheme": lyrics_draft.get("rhyme_scheme") or "",
            "raw_text": raw_text[:1500],
        }
    has_vocal_notes = any(
        (t.get("instrument") or t.get("role")) == "vocal" and bool(t.get("notes"))
        for t in tracks
    )
    has_accompaniment_notes = any(
        (t.get("instrument") or t.get("role")) != "vocal" and bool(t.get("notes"))
        for t in tracks
    )
    if has_draft and not has_vocal_notes:
        ctx["workflow_stage"] = "lyrics_draft_only"
    elif has_vocal_notes and not has_accompaniment_notes:
        ctx["workflow_stage"] = "vocal_ready_needs_arrangement"
    elif has_vocal_notes and has_accompaniment_notes:
        ctx["workflow_stage"] = "arranged"
    if tracks and isinstance(current, dict):
        plan = current.get("plan") or {}
        score = current.get("score") or {}
        tempo = plan.get("tempo", 120)
        ppq = score.get("ppq", 480)
        vocal_summaries = []
        if rhyme_book is None:
            candidate = data_dir() / "xinyun.sqlite3"
            rhyme_book = RhymeBook(candidate) if candidate.is_file() else None
        elif not rhyme_book.path.is_file():
            rhyme_book = None
        for track in tracks:
            if (track.get("instrument") or track.get("role")) != "vocal":
                continue
            notes = track.get("notes") or []
            pitches = [n["pitch"] for n in notes if isinstance(n.get("pitch"), int)]
            try:
                analysis = analyze_vocal_lyrics(notes, tempo=tempo, ppq=ppq, rhyme_book=rhyme_book)
            except sqlite3.Error:
                analysis = analyze_vocal_lyrics(notes, tempo=tempo, ppq=ppq, rhyme_book=None)
            phrases_summary = []
            for p in analysis.get("phrases", []):
                text_str = "".join((s["lyric"] or "_") for s in p["slots"])
                entry = {
                    "phrase": p["index"] + 1,
                    "slots": p["slot_count"],
                    "text": text_str,
                }
                if p.get("rhyme_info"):
                    entry["rhyme"] = p["rhyme_info"].get("rhyme_names", [])
                if p.get("tone_warning"):
                    entry["tone_warning"] = p["tone_warning"]
                phrases_summary.append(entry)
            vocal_summaries.append({
                "role": track.get("role"),
                "name": track.get("name"),
                "voice_engine": track.get("voice_engine"),
                "voice_bank": track.get("voice_bank"),
                "pitch_range": [min(pitches), max(pitches)] if pitches else None,
                "common_rhyme_ids": analysis.get("common_rhyme_ids", []),
                "phrases": phrases_summary,
            })
        if vocal_summaries:
            ctx["vocal_analysis"] = vocal_summaries
    return ctx


def _plan_from_dict(value: dict) -> MusicPlan:
    return MusicPlan(value["tempo"], value["key"], value["mode"], tuple(value["meter"]), value["bars"], value["style"], tuple(value["tracks"]), tuple(value.get("warnings", [])))


def _score_from_dict(value: dict) -> MusicScore:
    from .midi import Note, Track
    return MusicScore(value["ppq"], value["length_ticks"], [
        Track(track["role"], track["name"], [
            Note(note.get("id", f"{track['role']}-{index + 1}"), note["pitch"], note["tick"], note["duration"], note["velocity"], note.get("vocal"))
            for index, note in enumerate(track["notes"])
        ], instrument=track.get("instrument"), muted=track.get("muted", False),
            voice_bank=track.get("voice_bank"), root_pitch=track.get("root_pitch", 60),
            volume=track.get("volume", 100) if type(track.get("volume")) is int else 100,
            pan=track.get("pan", 0) if type(track.get("pan")) is int else 0) for track in value["tracks"]
    ])


def main() -> None:
    parser = argparse.ArgumentParser(description="运行 musicCraft 本地 MIDI 工作台")
    parser.add_argument("--host", choices=("127.0.0.1", "localhost"), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--with-midi-worker",
        action=argparse.BooleanOptionalAction,
        default=parse_bool_env("MUSICCRAFT_WITH_MIDI_WORKER", True),
        help="随主服务一起启动本地 MIDI-GPT 侧车（默认开启，可用 --no-midi-worker 关闭）",
    )
    parser.add_argument("--midi-worker-port", type=int, default=None, help="本地 MIDI-GPT 侧车端口（默认 8010）")
    parser.add_argument("--midi-worker-model", default="prism_medium", help="本地 MIDI-GPT 侧车模型名称")
    parser.add_argument("--midi-worker-device", choices=("auto", "cuda", "cpu"), default="auto")
    parser.add_argument("--midi-worker-idle-unload", type=float, default=300.0)
    parser.add_argument(
        "--with-voice-worker",
        action=argparse.BooleanOptionalAction,
        default=parse_bool_env("MUSICCRAFT_WITH_VOICE_WORKER", True),
        help="随主服务一起启动本地 DiffSinger AI 人声侧车（默认开启，可用 --no-with-voice-worker 关闭）",
    )
    parser.add_argument("--voice-worker-port", type=int, default=None, help="本地 AI 人声侧车端口（默认 8767）")
    parser.add_argument("--voice-worker-device", choices=("auto", "cuda", "cpu"), default="auto")
    parser.add_argument("--voice-worker-idle-unload", type=float, default=90.0)
    args = parser.parse_args()
    if args.midi_worker_port is not None and not 1 <= args.midi_worker_port <= 65535:
        parser.error("--midi-worker-port 必须是 1–65535 的整数。")
    if args.voice_worker_port is not None and not 1 <= args.voice_worker_port <= 65535:
        parser.error("--voice-worker-port 必须是 1–65535 的整数。")

    store = ProjectStore()
    try:
        try:
            planner = _load_planner(store)
        except ValueError as error:
            parser.error(str(error))
        local_midi = _load_local_midi(store)
        if args.midi_worker_port is not None:
            local_midi = LocalMidiClient(**{**local_midi.config(), "base_url": f"http://127.0.0.1:{args.midi_worker_port}"})

        worker_messages = {
            "started": f"midi_worker: {local_midi.base_url}（已随主服务启动）",
            "reused": f"midi_worker: {local_midi.base_url}（检测到已在运行，直接复用）",
            "starting": f"midi_worker: {local_midi.base_url}（正在后台启动）",
            "missing": "midi_worker: 未检测到 .midigpt-venv，跳过自动启动（可使用 --no-midi-worker 关闭）",
            "failed": "midi_worker: 自动启动失败，主服务将继续运行并按配置回退至规则编曲",
            "disabled": "midi_worker: 已关闭自动启动（--no-midi-worker）",
        }
        voice_worker_url = os.getenv("MUSICCRAFT_VOICE_WORKER_URL", DEFAULT_VOICE_WORKER_URL)
        if args.voice_worker_port is not None:
            voice_worker_url = f"http://127.0.0.1:{args.voice_worker_port}"
        voice_messages = {
            "started": f"voice_worker: {voice_worker_url}（已随主服务启动）",
            "reused": f"voice_worker: {voice_worker_url}（检测到已在运行，直接复用）",
            "starting": f"voice_worker: {voice_worker_url}（正在后台启动）",
            "missing": "voice_worker: 未检测到 .voice-venv，跳过自动启动（可使用 --no-with-voice-worker 关闭）",
            "failed": "voice_worker: 自动启动失败，主服务将继续运行（人声将使用实时预览引擎）",
            "disabled": "voice_worker: 已关闭自动启动（--no-with-voice-worker）",
        }
        with MidiWorkerManager(
            enabled=args.with_midi_worker,
            base_url=local_midi.base_url,
            model=args.midi_worker_model,
            device=args.midi_worker_device,
            idle_unload_seconds=max(0.0, args.midi_worker_idle_unload),
        ) as worker, VoiceWorkerManager(
            enabled=args.with_voice_worker,
            base_url=voice_worker_url,
            device=args.voice_worker_device,
            idle_unload_seconds=max(0.0, args.voice_worker_idle_unload),
        ) as voice_worker:
            print(worker_messages.get(worker.status, f"midi_worker: {worker.status}"), flush=True)
            print(voice_messages.get(voice_worker.status, f"voice_worker: {voice_worker.status}"), flush=True)
            with WorkbenchServer(("127.0.0.1", args.port), planner, store, local_midi=local_midi, voice_worker=voice_worker) as server:
                print(f"musicCraft: http://{args.host}:{server.server_port}（远程模型）", flush=True)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
    finally:
        store.close()


def _load_planner(store: ProjectStore) -> RemotePlanner:
    from .remote_planner import DEFAULT_MAX_TOKENS, MAX_MAX_TOKENS, MIN_MAX_TOKENS

    raw_max_tokens = os.getenv("DEEPSEEK_MAX_TOKENS")
    max_tokens = DEFAULT_MAX_TOKENS
    if raw_max_tokens is not None:
        try:
            max_tokens = int(raw_max_tokens)
        except ValueError:
            max_tokens = 0
        if not MIN_MAX_TOKENS <= max_tokens <= MAX_MAX_TOKENS:
            raise ValueError(f"DEEPSEEK_MAX_TOKENS 必须是 {MIN_MAX_TOKENS}–{MAX_MAX_TOKENS} 的整数。")
    saved = store.setting(REMOTE_MODEL_SETTING)
    if saved:
        try:
            config = json.loads(saved)
            # Keep the output budget in the deployment .env file, so it can be
            # changed without editing the browser settings or database.
            if raw_max_tokens is not None and isinstance(config, dict):
                config["max_tokens"] = max_tokens
            return RemotePlanner.from_config(config)
        except (ValueError, RecursionError):
            pass
    try:
        return RemotePlanner.from_env(max_tokens=max_tokens)
    except ValueError:
        return RemotePlanner.empty(max_tokens=max_tokens)


def _load_local_midi(store: ProjectStore) -> LocalMidiClient:
    saved = store.setting(LOCAL_MIDI_SETTING)
    if saved:
        try:
            return LocalMidiClient.from_config(json.loads(saved))
        except (ValueError, RecursionError):
            pass
    return LocalMidiClient.default()
