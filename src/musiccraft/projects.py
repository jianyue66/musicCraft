"""SQLite-backed MIDI projects, conversations, and immutable score versions."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any


MAX_LYRICS_DRAFT_CHARS = 4000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_lyrics_draft() -> dict[str, str]:
    return {
        "raw_text": "",
        "theme": "",
        "style_hint": "pop",
        "rhyme_scheme": "",
        "updated_at": "",
    }


def normalize_lyrics_draft(raw: object, *, updated_at: str | None = None) -> dict[str, str]:
    """Validate and normalize a project-level lyrics draft payload."""
    base = default_lyrics_draft()
    if raw is None:
        if updated_at is not None:
            base["updated_at"] = updated_at
        return base
    if isinstance(raw, str):
        raw_dict: dict[str, Any] = {"raw_text": raw}
    elif isinstance(raw, dict):
        raw_dict = raw
    else:
        raise ValueError("词稿数据必须是字符串或 JSON 对象。")

    limits = {
        "raw_text": (MAX_LYRICS_DRAFT_CHARS, "词稿正文"),
        "theme": (200, "主题"),
        "style_hint": (60, "风格提示"),
        "rhyme_scheme": (40, "韵脚/韵部"),
        "updated_at": (64, "更新时间"),
    }
    for key, (limit, label) in limits.items():
        if key not in raw_dict or raw_dict[key] is None:
            continue
        value = raw_dict[key]
        if not isinstance(value, str):
            raise ValueError(f"{label}必须是字符串。")
        if len(value) > limit:
            raise ValueError(f"{label}不能超过 {limit} 字。")
        if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
            raise ValueError(f"{label}包含无效字符。")
        base[key] = value
    if updated_at is not None:
        base["updated_at"] = updated_at
    return base


@dataclass(frozen=True)
class Project:
    id: str
    title: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Session:
    id: str
    title: str
    created_at: str


@dataclass(frozen=True)
class ConversationRevision:
    version: int
    turn_id: int


class ConversationChanged(ValueError):
    """The model response was based on an outdated conversation or score."""


class ScoreVersionChanged(ValueError):
    def __init__(self, latest_version: int) -> None:
        super().__init__(f"乐谱已更新至版本 {latest_version}，当前草稿未保存。")
        self.latest_version = latest_version


class ProjectNotFound(LookupError):
    """The project no longer exists when a write is attempted."""


class ProjectStore:
    def __init__(self, path: str | None = None) -> None:
        database = path or os.getenv("MUSICCRAFT_DB_PATH", "~/.local/share/musiccraft/projects.sqlite3")
        self.path = Path(database).expanduser()
        if str(self.path) != ":memory:":
            self.path = self.path.resolve()
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if os.name == "posix":
                # Restrict the existing database and journals before SQLite opens them.
                for suffix in ("", "-wal", "-shm", "-journal"):
                    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
                    try:
                        fd = os.open(f"{self.path}{suffix}", flags if suffix else flags | os.O_CREAT, 0o600)
                    except FileNotFoundError:
                        if not suffix:
                            raise
                        continue
                    try:
                        if not stat.S_ISREG(os.fstat(fd).st_mode):
                            raise ValueError("项目数据库和日志必须是普通文件。")
                        os.fchmod(fd, 0o600)
                    finally:
                        os.close(fd)
        self.connection = sqlite3.connect(self.path, check_same_thread=False)
        self.write_lock = RLock()
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY, title TEXT NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS turns (
                id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL,
                role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL,
                FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL,
                version_no INTEGER NOT NULL, request TEXT NOT NULL,
                plan_json TEXT NOT NULL, score_json TEXT NOT NULL,
                midi BLOB NOT NULL, created_at TEXT NOT NULL,
                UNIQUE(project_id, version_no),
                FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS turns_project ON turns(project_id, id);
            CREATE INDEX IF NOT EXISTS versions_project ON versions(project_id, version_no);
            CREATE TABLE IF NOT EXISTS settings (
                name TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
                title TEXT NOT NULL, created_at TEXT NOT NULL,
                FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS sessions_project ON sessions(project_id, created_at);
        """)
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            project_columns = self.connection.execute("PRAGMA table_info(projects)").fetchall()
            if not any(column["name"] == "lyrics_draft" for column in project_columns):
                self.connection.execute("ALTER TABLE projects ADD COLUMN lyrics_draft TEXT NOT NULL DEFAULT ''")
            columns = self.connection.execute("PRAGMA table_info(turns)").fetchall()
            if not any(column["name"] == "session_id" for column in columns):
                self.connection.execute("ALTER TABLE turns ADD COLUMN session_id TEXT REFERENCES sessions(id)")
            self.connection.execute("""
                INSERT OR IGNORE INTO sessions(id, project_id, title, created_at)
                SELECT id, id, '默认会话', created_at FROM projects
            """)
            self.connection.execute("UPDATE turns SET session_id = project_id WHERE session_id IS NULL")
            self.connection.execute("CREATE INDEX IF NOT EXISTS turns_session ON turns(project_id, session_id, id)")
        self.connection.execute("PRAGMA foreign_keys=ON")

    def close(self) -> None:
        self.connection.close()

    def setting(self, name: str) -> str | None:
        with self.write_lock:
            row = self.connection.execute("SELECT value FROM settings WHERE name = ?", (name,)).fetchone()
            return str(row["value"]) if row else None

    def save_setting(self, name: str, value: str) -> None:
        with self.write_lock, self.connection:
            self.connection.execute(
                "INSERT INTO settings(name, value) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value = excluded.value",
                (name, value),
            )

    def create(self, title: str = "未命名 MIDI 项目", *, lyrics_draft: object = None) -> Project:
        with self.write_lock, self.connection:
            return self._insert_project(title, lyrics_draft=lyrics_draft)

    def _insert_project(self, title: str, lyrics_draft: object = None) -> Project:
        now = _now()
        project = Project(str(uuid.uuid4()), title[:100] or "未命名 MIDI 项目", now, now)
        draft_json = ""
        if lyrics_draft is not None:
            normalized = normalize_lyrics_draft(lyrics_draft, updated_at=now)
            draft_json = json.dumps(normalized, ensure_ascii=False)
        self.connection.execute(
            "INSERT INTO projects(id, title, created_at, updated_at, lyrics_draft) VALUES (?, ?, ?, ?, ?)",
            (project.id, project.title, project.created_at, project.updated_at, draft_json),
        )
        self.connection.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)",
                                (project.id, project.id, "默认会话", now))
        return project

    def create_import(self, title: str, plan: dict, score: dict, midi: bytes) -> Project:
        with self.write_lock, self.connection:
            project = self._insert_project(title)
            self._insert_version(project.id, 1, "导入 MIDI 文件", plan, score, midi, project.created_at)
        return project

    def update(self, project_id: str, title: str) -> Project | None:
        now = _now()
        with self.write_lock, self.connection:
            self.connection.execute("UPDATE projects SET title = ?, updated_at = ? WHERE id = ?", (title[:100] or "未命名 MIDI 项目", now, project_id))
            return self.get(project_id)

    def delete(self, project_id: str) -> bool:
        with self.write_lock, self.connection:
            # The foreign keys cascade to versions, sessions and conversation turns.
            return self.connection.execute("DELETE FROM projects WHERE id = ?", (project_id,)).rowcount == 1

    def list(self) -> list[Project]:
        with self.write_lock:
            rows = self.connection.execute(
                "SELECT id, title, created_at, updated_at FROM projects ORDER BY updated_at DESC"
            ).fetchall()
            return [Project(**dict(row)) for row in rows]

    def get(self, project_id: str) -> Project | None:
        with self.write_lock:
            row = self.connection.execute(
                "SELECT id, title, created_at, updated_at FROM projects WHERE id = ?",
                (project_id,),
            ).fetchone()
            return Project(**dict(row)) if row else None

    def get_lyrics_draft(self, project_id: str) -> dict[str, str] | None:
        with self.write_lock:
            row = self.connection.execute(
                "SELECT lyrics_draft FROM projects WHERE id = ?",
                (project_id,),
            ).fetchone()
            if row is None:
                return None
            raw = row["lyrics_draft"]
            if not raw:
                return default_lyrics_draft()
            try:
                parsed = json.loads(raw)
                return normalize_lyrics_draft(parsed)
            except (ValueError, TypeError):
                return default_lyrics_draft()

    def update_lyrics_draft(self, project_id: str, draft: object) -> dict[str, str] | None:
        now = _now()
        normalized = normalize_lyrics_draft(draft, updated_at=now)
        encoded = json.dumps(normalized, ensure_ascii=False)
        with self.write_lock, self.connection:
            cursor = self.connection.execute(
                "UPDATE projects SET lyrics_draft = ?, updated_at = ? WHERE id = ?",
                (encoded, now, project_id),
            )
            if cursor.rowcount == 0:
                return None
        return normalized

    def _require_project(self, project_id: str) -> None:
        if self.get(project_id) is None:
            raise ProjectNotFound("项目不存在或已被删除。")

    def detail(self, project_id: str) -> dict[str, Any] | None:
        with self.write_lock:
            project = self.get(project_id)
            if not project:
                return None
            lyrics_draft = self.get_lyrics_draft(project_id) or default_lyrics_draft()
            sessions = self.sessions(project_id)
            versions = self.connection.execute("SELECT id, version_no, request, created_at FROM versions WHERE project_id = ? ORDER BY version_no", (project_id,)).fetchall()
            latest = self.version(project_id, versions[-1]["version_no"]) if versions else None
        return {
            "project": {**asdict(project), "lyrics_draft": lyrics_draft},
            "lyrics_draft": lyrics_draft,
            "sessions": [asdict(session) for session in sessions],
            "versions": [dict(row) for row in versions],
            "latest_version": latest,
        }

    def version(self, project_id: str, version: int) -> dict[str, Any] | None:
        with self.write_lock:
            row = self.connection.execute(
                "SELECT version_no, plan_json, score_json FROM versions WHERE project_id = ? AND version_no = ?",
                (project_id, version),
            ).fetchone()
            if row is None:
                return None
            return {"version_no": row["version_no"], "plan": json.loads(row["plan_json"]),
                    "score": json.loads(row["score_json"])}

    def sessions(self, project_id: str) -> list[Session]:
        with self.write_lock:
            rows = self.connection.execute(
                "SELECT id, title, created_at FROM sessions WHERE project_id = ? ORDER BY created_at, id", (project_id,),
            ).fetchall()
            return [Session(**dict(row)) for row in rows]

    def session(self, project_id: str, session_id: str) -> Session | None:
        with self.write_lock:
            row = self.connection.execute(
                "SELECT id, title, created_at FROM sessions WHERE project_id = ? AND id = ?", (project_id, session_id),
            ).fetchone()
            return Session(**dict(row)) if row else None

    def create_session(self, project_id: str, title: str) -> Session:
        with self.write_lock, self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self._require_project(project_id)
            if not title:
                count = self.connection.execute("SELECT COUNT(*) FROM sessions WHERE project_id = ?", (project_id,)).fetchone()[0]
                title = f"会话 {count + 1}"
            session = Session(str(uuid.uuid4()), title, _now())
            self.connection.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)",
                                    (session.id, project_id, session.title, session.created_at))
        return session

    def rename_session(self, project_id: str, session_id: str, title: str) -> Session | None:
        with self.write_lock, self.connection:
            self.connection.execute("UPDATE sessions SET title = ? WHERE project_id = ? AND id = ?",
                                    (title, project_id, session_id))
            return self.session(project_id, session_id)

    def turns(self, project_id: str, session_id: str) -> list[dict[str, str]]:
        with self.write_lock:
            rows = self.connection.execute("""
                SELECT role, content, created_at FROM turns WHERE project_id = ? AND session_id = ? ORDER BY id
            """, (project_id, session_id)).fetchall()
            return [dict(row) for row in rows]

    def context(self, project_id: str, session_id: str, max_messages: int) -> tuple[dict[str, Any] | None, list[dict[str, str]], ConversationRevision]:
        with self.write_lock:
            latest = self.connection.execute("""
                SELECT version_no, plan_json, score_json FROM versions
                WHERE project_id = ? ORDER BY version_no DESC LIMIT 1
            """, (project_id,)).fetchone()
            turns = self.connection.execute("""
                SELECT id, role, content FROM turns WHERE project_id = ? AND session_id = ? ORDER BY id DESC LIMIT ?
            """, (project_id, session_id, max_messages)).fetchall()
        current = None
        if latest:
            current = {"plan": json.loads(latest["plan_json"]), "score": json.loads(latest["score_json"])}
        history = [{"role": row["role"], "content": row["content"]} for row in reversed(turns)]
        revision = ConversationRevision(latest["version_no"] if latest else 0, turns[0]["id"] if turns else 0)
        return current, history, revision

    def _check_revision(self, project_id: str, session_id: str, expected: ConversationRevision, *,
                        check_version: bool = True) -> None:
        row = self.connection.execute("""
            SELECT (SELECT COALESCE(MAX(version_no), 0) FROM versions WHERE project_id = ?) AS version,
                   (SELECT COALESCE(MAX(id), 0) FROM turns WHERE project_id = ? AND session_id = ?) AS turn_id
        """, (project_id, project_id, session_id)).fetchone()
        actual = ConversationRevision(**dict(row))
        changed = actual != expected if check_version else actual.turn_id != expected.turn_id
        if changed:
            raise ConversationChanged("等待回复期间，乐谱或会话已更新。请重试以使用最新内容。")

    def _append_exchange(self, project_id: str, session_id: str, request: str, reply: str, now: str) -> None:
        self.connection.executemany("""
            INSERT INTO turns(project_id, session_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)
        """, ((project_id, session_id, "user", request, now), (project_id, session_id, "assistant", reply, now)))

    def save_question(self, project_id: str, request: str, question: str, *,
                      session_id: str, expected: ConversationRevision,
                      check_version: bool = True) -> None:
        now = _now()
        with self.write_lock, self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self._require_project(project_id)
            self._check_revision(project_id, session_id, expected, check_version=check_version)
            self._append_exchange(project_id, session_id, request, question, now)
            self.connection.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))

    def save_draft_turn(self, project_id: str, request: str, reply_payload: dict[str, Any], *,
                        session_id: str, expected: ConversationRevision) -> None:
        now = _now()
        reply = json.dumps(reply_payload, ensure_ascii=False, separators=(",", ":"))
        with self.write_lock, self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self._require_project(project_id)
            self._check_revision(project_id, session_id, expected, check_version=False)
            self._append_exchange(project_id, session_id, request, reply, now)
            self.connection.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))

    def save_version(self, project_id: str, request: str, plan: dict, score: dict, midi: bytes, *,
                     session_id: str | None = None, expected: ConversationRevision | None = None,
                     expected_version: int | None = None, reply_meta: dict[str, Any] | None = None) -> int:
        now = _now()
        with self.write_lock, self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self._require_project(project_id)
            if session_id is not None and expected is not None:
                self._check_revision(project_id, session_id, expected)
            row = self.connection.execute("SELECT COALESCE(MAX(version_no), 0) + 1 AS next FROM versions WHERE project_id = ?", (project_id,)).fetchone()
            version = int(row["next"])
            if expected_version is not None and expected_version != version - 1:
                raise ScoreVersionChanged(version - 1)
            if session_id is not None:
                reply_payload = {"version": version, "plan": plan, **(reply_meta or {})}
                reply = json.dumps(reply_payload, ensure_ascii=False, separators=(",", ":"))
                self._append_exchange(project_id, session_id, request, reply, now)
            self._insert_version(project_id, version, request, plan, score, midi, now)
            self.connection.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (now, project_id))
        return version

    def _insert_version(self, project_id: str, version: int, request: str, plan: dict,
                        score: dict, midi: bytes, now: str) -> None:
        self.connection.execute("""
            INSERT INTO versions(project_id, version_no, request, plan_json, score_json, midi, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (project_id, version, request, json.dumps(plan, ensure_ascii=False),
              json.dumps(score, ensure_ascii=False), midi, now))

    def midi(self, project_id: str, version: int) -> bytes | None:
        with self.write_lock:
            row = self.connection.execute("SELECT midi FROM versions WHERE project_id = ? AND version_no = ?", (project_id, version)).fetchone()
            return bytes(row["midi"]) if row else None
