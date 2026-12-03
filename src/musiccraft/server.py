"""Local HTTP interface for the workbench."""

import argparse
import base64
import json
import os
import re
import sqlite3
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from threading import Lock
from urllib.parse import quote, urlsplit

from .midi import arrange, encode_midi
from .projects import ConversationChanged, ProjectStore
from .editing import MAX_OPERATIONS, EditError, apply_edits, validate_plan
from .midi import MusicScore
from .planner import MusicPlan
from .remote_planner import ContextLimitExceeded, RemotePlanner, RemotePlannerError, RemotePlannerTimeout

ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
MAX_REQUEST_BYTES = 1_048_576
MAX_PROMPT_LENGTH = 1000
MAX_SESSION_TITLE_LENGTH = 80
REMOTE_MODEL_SETTING = "remote_model"


class WorkbenchServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], planner: RemotePlanner, store: ProjectStore) -> None:
        self.planner = planner
        self.store = store
        self.settings_lock = Lock()
        super().__init__(address, Handler)

    def update_planner(self, payload: dict) -> RemotePlanner:
        with self.settings_lock:
            current = self.planner
            config = {
                **payload,
                "timeout": payload.get("timeout", current.timeout),
                "context_limit": payload.get("context_limit", current.context_limit),
                "max_tokens": payload.get("max_tokens", current.max_tokens),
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
        path = urlsplit(self.path).path
        if path == "/api/settings/remote-model":
            self.send_json(200, self.server.planner.public_config(), no_store=True)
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
            if len(parts) == 7 and parts[4] == "versions" and parts[6] == "midi":
                try: version = int(parts[5])
                except ValueError: version = 0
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
        path = urlsplit(self.path).path
        if path == "/api/projects":
            payload = self.read_json()
            if payload is None:
                return
            title = payload.get("title", "未命名 MIDI 项目") if isinstance(payload, dict) else "未命名 MIDI 项目"
            if not isinstance(title, str): self.send_json(400, {"error": "项目名称无效。"}); return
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
                session = self.server.store.create_session(project_id, title)
                self.send_json(201, {"session": asdict(session)})
            return
        if path.startswith("/api/projects/") and path.endswith("/manual"):
            project_id = path.split("/")[3]
            if self.server.store.get(project_id) is None:
                self.send_error(404); return
            payload = self.read_json()
            if payload is None:
                return
            if not isinstance(payload, dict) or not isinstance(payload.get("plan"), dict) or not isinstance(payload.get("score"), dict):
                self.send_json(400, {"error": "手动编辑数据无效。"}); return
            try:
                validate_plan(payload["plan"])
                plan = _plan_from_dict(payload["plan"])
                score = _score_from_dict(payload["score"])
                midi = encode_midi(plan, score)
                version = self.server.store.save_version(project_id, "用户手动编辑 MIDI", payload["plan"], payload["score"], midi)
            except (ValueError, KeyError, TypeError) as error:
                self.send_json(422, {"error": f"手动编辑数据未通过校验：{error}"}); return
            self.send_json(201, {"project_id": project_id, "version": version, "type": "manual", "plan": payload["plan"], "score": payload["score"], "midi_base64": base64.b64encode(midi).decode("ascii")})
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
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_PROMPT_LENGTH:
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
        try:
            response = planner.plan(text, current, history)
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
            plan = _plan_from_dict(plan_data)
            score = _score_from_dict(score_data)
            midi = encode_midi(plan, score)
        except (EditError, ValueError, KeyError, TypeError) as error:
            self.send_json(422, {"error": f"模型生成结果未通过校验：{error}"})
            return
        try:
            version = self.server.store.save_version(project_id, text, plan_data, score_data, midi,
                                                     session_id=session_id, expected=revision)
        except ConversationChanged as error:
            self.send_json(409, {"error": str(error)})
            return
        self.send_json(201, {
            "project_id": project_id, "session_id": session_id, "version": version,
            "type": response["type"], "operations": response.get("operations", []), "seed_melody": response.get("seed_melody"), "plan": plan_data,
            "planner_source": planner.provider,
            "score": score_data,
            "midi_base64": base64.b64encode(midi).decode("ascii"),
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
        if payload is None or not isinstance(payload.get("title"), str):
            self.send_json(400, {"error": "项目名称无效。"})
            return
        self.send_json(200, {"project": asdict(self.server.store.update(project_id, payload["title"]))})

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
        self.send_json(200, planner.public_config(), no_store=True)

    def read_json(self) -> dict | None:
        try: length = int(self.headers.get("Content-Length", "0"))
        except ValueError: length = 0
        if not 0 < length <= MAX_REQUEST_BYTES:
            self.send_json(413 if length > MAX_REQUEST_BYTES else 400, {"error": "请求大小无效。"}); return None
        try:
            value = json.loads(self.rfile.read(length).decode("utf-8"))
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
            Note(note.get("id", f"{track['role']}-{index + 1}"), note["pitch"], note["tick"], note["duration"], note["velocity"])
            for index, note in enumerate(track["notes"])
        ], instrument=track.get("instrument")) for track in value["tracks"]
    ])


def main() -> None:
    parser = argparse.ArgumentParser(description="运行 musicCraft 本地 MIDI 工作台")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    store = ProjectStore()
    try:
        with WorkbenchServer((args.host, args.port), _load_planner(store), store) as server:
            print(f"musicCraft: http://{args.host}:{server.server_port}（远程模型）", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
    finally:
        store.close()


def _load_planner(store: ProjectStore) -> RemotePlanner:
    configured_max_tokens = os.getenv("DEEPSEEK_MAX_TOKENS")
    saved = store.setting(REMOTE_MODEL_SETTING)
    if saved:
        try:
            config = json.loads(saved)
            # Keep the output budget in the deployment .env file, so it can be
            # changed without editing the browser settings or database.
            if configured_max_tokens is not None:
                config["max_tokens"] = int(configured_max_tokens)
            return RemotePlanner.from_config(config)
        except (ValueError, RecursionError):
            pass
    try:
        return RemotePlanner.from_env()
    except ValueError:
        return RemotePlanner.empty()
