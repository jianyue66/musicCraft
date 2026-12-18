"""Local HTTP interface for the workbench."""

import argparse
import json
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

from .midi import arrange, encode_midi
from .projects import ConversationChanged, ProjectNotFound, ProjectStore, ScoreVersionChanged
from .editing import MAX_OPERATIONS, EditError, apply_edits, validate_plan, validate_score
from .midi import MusicScore
from .midi_import import decode_midi
from .planner import MusicPlan
from .remote_planner import ContextLimitExceeded, RemotePlanner, RemotePlannerError, RemotePlannerTimeout
from .rhyme import HAN, RhymeBook, data_dir
from .voice import MAX_VOICE_BYTES, VoiceLibrary, lyric_pinyin

ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/voice.js": ("voice.js", "text/javascript; charset=utf-8"),
    "/rhyme.js": ("rhyme.js", "text/javascript; charset=utf-8"),
}
MAX_REQUEST_BYTES = 1_048_576
MAX_MANUAL_REQUEST_BYTES = 8 * MAX_REQUEST_BYTES
MAX_PROMPT_LENGTH = 1000
MAX_SESSION_TITLE_LENGTH = 80
REMOTE_MODEL_SETTING = "remote_model"


class WorkbenchServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], planner: RemotePlanner, store: ProjectStore) -> None:
        self.planner = planner
        self.max_tokens_locked = os.getenv("DEEPSEEK_MAX_TOKENS") is not None
        self.store = store
        self.settings_lock = Lock()
        self.voices = VoiceLibrary(Path(os.getenv("MUSICCRAFT_VOICE_DIR", "voice")).resolve())
        self.rhymes = RhymeBook(data_dir() / "xinyun.sqlite3")
        super().__init__(address, Handler)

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
        voice_route = re.fullmatch(r"/api/voices/([0-9a-f]{32})(/sample)?", path)
        if voice_route:
            bank, sample_route = voice_route.groups()
            if not sample_route:
                manifest = self.server.voices.manifest(bank)
                if manifest:
                    self.send_json(200, manifest)
                    return
            else:
                alias = parse_qs(url.query).get("alias", [""])[0]
                sample = self.server.voices.sample(bank, alias)
                if sample:
                    self.send_bytes(200, "audio/wav", sample.read_bytes())
                    return
            self.send_json(404, {"error": "找不到此人声音源或音素。"})
            return
        if path == "/api/settings/remote-model":
            self.send_remote_model(self.server.planner)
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
            self.send_json(201, {"project": asdict(self.server.store.create(title))})
            return
        parts = path.split("/")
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
        if len(parts) != 5 or parts[1:3] != ["api", "projects"] or parts[4] != "messages":
            self.send_error(404)
            return

        project_id = parts[3]
        if self.server.store.get(project_id) is None: self.send_error(404); return
        payload = self.read_json()
        if payload is None:
            return
        text = payload.get("text") if isinstance(payload, dict) else None
        if (not isinstance(text, str) or not text.strip() or len(text) > MAX_PROMPT_LENGTH
                or re.search(r"[\ud800-\udfff]", text)):
            self.send_json(400, {"error": f"请输入 1–{MAX_PROMPT_LENGTH} 字的修改要求。"}); return
        session_id = payload.get("session_id", project_id)
        if not isinstance(session_id, str) or self.server.store.session(project_id, session_id) is None:
            self.send_json(404, {"error": "会话不存在。"})
            return
        planner = self.server.planner
        if not planner.api_key:
            self.send_json(503, {"error": "请先在远程模型设置中配置 Base URL 和 API Key。"})
            return
        # Even the shortest serialized message occupies more than 25 characters.
        current, history, revision = self.server.store.context(project_id, session_id, planner.context_limit // 25)
        if "version" in payload:
            version = payload["version"]
            if type(version) is not int or version < 0:
                self.send_json(400, {"error": "乐谱版本号无效。"})
                return
            if version != revision.version:
                self.send_json(409, {"error": "请打开最新乐谱版本，再发送给助手。"})
                return
        planner_current = current
        if "timeline_range" in payload:
            selection = payload["timeline_range"]
            fields = ("start_tick", "end_tick", "version")
            if not isinstance(selection, dict) or any(type(selection.get(field)) is not int for field in fields):
                self.send_json(400, {"error": "时间选区数据无效。"})
                return
            if not current or selection["version"] != revision.version:
                self.send_json(409, {"error": "请打开最新版本并重新选择时间段，再发送给助手。"})
                return
            start, end = selection["start_tick"], selection["end_tick"]
            if not 0 <= start < end <= current["score"]["length_ticks"]:
                self.send_json(422, {"error": "时间选区超出乐谱范围，或起止位置相同。"})
                return
            planner_current = {**current, "timeline_range": {"start_tick": start, "end_tick": end}}
        try:
            response = planner.plan(text, planner_current, history)
        except ContextLimitExceeded as error:
            self.send_json(422, {"error": str(error)})
            return
        except RemotePlannerTimeout as error:
            self.send_json(504, {"error": str(error)})
            return
        except RemotePlannerError as error:
            self.send_json(502, {"error": str(error)})
            return
        if response["type"] == "question":
            try:
                self.server.store.save_question(project_id, text, response["question"], session_id=session_id, expected=revision)
            except ProjectNotFound as error:
                self.send_json(404, {"error": str(error)})
                return
            except ConversationChanged as error:
                self.send_json(409, {"error": str(error)})
                return
            self.send_json(200, {"project_id": project_id, "session_id": session_id, "type": "question", "question": response["question"]})
            return
        try:
            operations = response.get("operations", [])
            if len(operations) > MAX_OPERATIONS:
                raise EditError("编辑操作数量超过限制。")
            if response["type"] == "generate":
                plan_data = response["plan"]
                validate_plan(plan_data)
                score_data = asdict(arrange(_plan_from_dict(plan_data), response["seed_melody"]))
                operations = []
            elif current:
                plan_data, score_data = current["plan"], current["score"]
            else:
                plan_data = {"tempo": 90, "key": "C", "mode": "major", "meter": [4, 4], "bars": 8, "style": "pop", "tracks": ["piano", "bass", "melody", "drums"], "warnings": []}
                # Apply the initial plan before generating its notes.
                initial_count = 0
                for operation in operations:
                    if not isinstance(operation, dict) or operation.get("type") != "update_plan":
                        break
                    initial_count += 1
                plan_data, _ = apply_edits(plan_data, {}, operations[:initial_count])
                score_data = asdict(arrange(_plan_from_dict(plan_data)))
                operations = operations[initial_count:]
            plan_data, score_data = apply_edits(plan_data, score_data, operations)
            validate_score(plan_data, score_data)
            plan = _plan_from_dict(plan_data)
            score = _score_from_dict(score_data)
            midi = encode_midi(plan, score)
        except (EditError, ValueError, KeyError, TypeError) as error:
            self.send_json(422, {"error": f"模型生成结果未通过校验：{error}"})
            return
        try:
            version = self.server.store.save_version(project_id, text, plan_data, score_data, midi,
                                                     session_id=session_id, expected=revision)
        except ProjectNotFound as error:
            self.send_json(404, {"error": str(error)})
            return
        except ConversationChanged as error:
            self.send_json(409, {"error": str(error)})
            return
        self.send_json(201, {
            "project_id": project_id, "session_id": session_id, "version": version,
            "type": response["type"],
        })

    def do_PUT(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/settings/remote-model":
            self.update_remote_model()
            return
        parts = path.split("/")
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
            self.send_json(415, {"error": "请选择 UTAU 音源文件夹或 ZIP。"})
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


def _plan_from_dict(value: dict) -> MusicPlan:
    return MusicPlan(value["tempo"], value["key"], value["mode"], tuple(value["meter"]), value["bars"], value["style"], tuple(value["tracks"]), tuple(value.get("warnings", [])))


def _score_from_dict(value: dict) -> MusicScore:
    from .midi import Note, Track
    return MusicScore(value["ppq"], value["length_ticks"], [
        Track(track["role"], track["name"], [
            Note(note.get("id", f"{track['role']}-{index + 1}"), note["pitch"], note["tick"], note["duration"], note["velocity"], note.get("vocal"))
            for index, note in enumerate(track["notes"])
        ], instrument=track.get("instrument"), muted=track.get("muted", False),
            voice_bank=track.get("voice_bank"), root_pitch=track.get("root_pitch", 60)) for track in value["tracks"]
    ])


def main() -> None:
    parser = argparse.ArgumentParser(description="运行 musicCraft 本地 MIDI 工作台")
    parser.add_argument("--host", choices=("127.0.0.1", "localhost"), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    store = ProjectStore()
    try:
        try:
            planner = _load_planner(store)
        except ValueError as error:
            parser.error(str(error))
        with WorkbenchServer(("127.0.0.1", args.port), planner, store) as server:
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
