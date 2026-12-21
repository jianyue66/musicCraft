"""Lifecycle management and cached phrase synthesis for the local DiffSinger voice_worker."""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .vocal_compile import compile_vocal_phrase, segment_vocal_phrases

DEFAULT_VOICE_WORKER_URL = "http://127.0.0.1:8767"
CACHE_HASH_RE = re.compile(r"^[0-9a-f]{16}$")


class VoiceWorkerError(RuntimeError):
    """Raised when local DiffSinger synthesis fails."""


class VoiceWorkerManager:
    """Co-launch, monitor, unload VRAM, and shut down the local DiffSinger ONNX sidecar."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        base_url: str = DEFAULT_VOICE_WORKER_URL,
        device: str = "auto",
        idle_unload_seconds: float = 90.0,
        python_path: Path | None = None,
        script_path: Path | None = None,
    ) -> None:
        self.enabled = enabled
        self.base_url = base_url.rstrip("/")
        self.device = device
        self.idle_unload_seconds = idle_unload_seconds

        repo_root = Path(__file__).resolve().parents[2]
        if python_path is None:
            env_py = os.getenv("MUSICCRAFT_VOICE_WORKER_PYTHON", "").strip()
            python_path = Path(env_py).expanduser() if env_py else (repo_root / ".voice-venv" / "bin" / "python")
        if script_path is None:
            script_path = repo_root / "services" / "voice_worker" / "server.py"

        self.python_path = python_path
        self.script_path = script_path

        parsed = urlsplit(self.base_url)
        raw_host = parsed.hostname or "127.0.0.1"
        self.host = "127.0.0.1" if raw_host == "::1" else raw_host
        self.port = parsed.port or 8767
        self._process: subprocess.Popen | None = None
        self.status = "disabled"

    def _fetch_health(self) -> dict | None:
        try:
            response = httpx.get(
                f"{self.base_url}/health",
                timeout=0.8,
                follow_redirects=False,
                trust_env=False,
            )
            if response.status_code == 200:
                data = response.json()
                return data if isinstance(data, dict) else {"ok": True}
        except (httpx.RequestError, ValueError, UnicodeError):
            pass
        return None

    def _check_health(self) -> bool:
        return self._fetch_health() is not None

    def start(self, *, wait_seconds: float = 8.0) -> str:
        if not self.enabled:
            self.status = "disabled"
            return self.status
        if self._check_health():
            self.status = "reused"
            return self.status
        if not self.python_path.is_file() or not self.script_path.is_file():
            self.status = "missing"
            return self.status

        cmd = [
            str(self.python_path),
            str(self.script_path),
            "--host",
            self.host,
            "--port",
            str(self.port),
            "--device",
            self.device,
            "--idle-unload-seconds",
            str(self.idle_unload_seconds),
        ]
        try:
            self._process = subprocess.Popen(cmd)
        except OSError:
            self._process = None
            self.status = "failed"
            return self.status

        deadline = time.monotonic() + max(0.0, wait_seconds)
        while True:
            if self._process.poll() is not None:
                self.stop()
                self.status = "failed"
                return self.status
            if self._check_health():
                self.status = "started"
                return self.status
            if time.monotonic() >= deadline:
                self.status = "starting"
                return self.status
            time.sleep(0.2)

    def stop(self) -> None:
        proc = self._process
        if proc is None:
            return
        self._process = None
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
        except OSError:
            pass

    def status_snapshot(self) -> dict:
        health = self._fetch_health() if self.enabled else None
        return {
            "enabled": self.enabled,
            "available": health is not None,
            "status": self.status,
            "url": self.base_url,
            "provider": (health or {}).get("provider", "idle"),
            "loaded_bank_id": (health or {}).get("loaded_bank_id"),
            "idle_seconds": (health or {}).get("idle_seconds", 0.0),
            "idle_unload_seconds": (health or {}).get("idle_unload_seconds", self.idle_unload_seconds),
        }

    def unload(self) -> dict:
        if not self.enabled:
            return {"ok": False, "provider": "disabled"}
        try:
            response = httpx.post(
                f"{self.base_url}/unload",
                timeout=3.0,
                follow_redirects=False,
                trust_env=False,
            )
            data = response.json()
            if isinstance(data, dict):
                return data
        except (httpx.RequestError, ValueError, UnicodeError):
            pass
        return {"ok": False, "provider": "offline"}

    def __enter__(self) -> "VoiceWorkerManager":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.stop()


def cache_wav_path(cache_dir: Path, phrase_hash: str) -> Path:
    if not CACHE_HASH_RE.fullmatch(phrase_hash):
        raise ValueError("无效的乐句缓存标识。")
    return cache_dir / f"{phrase_hash}.wav"


def build_vocal_phrase_plan(
    notes: list[dict],
    *,
    tempo: float,
    ppq: int,
    voice_bank: str | None,
    root_pitch: int,
    cache_dir: Path,
) -> list[dict]:
    phrases = segment_vocal_phrases(
        notes,
        tempo,
        ppq,
        voice_bank=voice_bank,
        root_pitch=root_pitch,
    )
    out = []
    for phrase in phrases:
        wav_path = cache_dir / f"{phrase['hash']}.wav"
        cached = wav_path.is_file() and wav_path.stat().st_size > 44
        out.append({
            "id": phrase["id"],
            "index": phrase["index"],
            "start_tick": phrase["start_tick"],
            "end_tick": phrase["end_tick"],
            "start_sec": phrase["start_sec"],
            "end_sec": phrase["end_sec"],
            "hash": phrase["hash"],
            "text_preview": phrase["text_preview"],
            "cached": cached,
            "audio_url": f"/api/vocal-cache/{phrase['hash']}.wav" if cached else None,
        })
    return out


def render_vocal_phrases(
    notes: list[dict],
    *,
    tempo: float,
    ppq: int,
    bank_manifest: dict,
    bank_dir: Path,
    root_pitch: int,
    cache_dir: Path,
    worker_url: str = DEFAULT_VOICE_WORKER_URL,
    phrase_ids: list[str] | None = None,
) -> list[dict]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    phrases = segment_vocal_phrases(
        notes,
        tempo,
        ppq,
        voice_bank=bank_manifest.get("id"),
        root_pitch=root_pitch,
    )
    selected = set(phrase_ids) if phrase_ids else None
    results: list[dict] = []

    if bank_manifest.get("engine") != "diffsinger":
        raise VoiceWorkerError("仅支持 DiffSinger AI 声库渲染。")

    for phrase in phrases:
        wav_path = cache_wav_path(cache_dir, phrase["hash"])
        already_cached = wav_path.is_file() and wav_path.stat().st_size > 44
        if (selected is None or phrase["id"] in selected) and not already_cached:
            compiled = compile_vocal_phrase(phrase, bank_manifest, tempo, ppq=ppq)
            compiled["bank_dir"] = str(bank_dir)
            compiled["acoustic"] = bank_manifest.get("acoustic")
            compiled["vocoder"] = bank_manifest.get("vocoder")
            compiled["config_dir"] = bank_manifest.get("config_dir") or "."
            compiled["dsdicts"] = bank_manifest.get("dsdicts") or {}
            compiled["txt_dicts"] = bank_manifest.get("txt_dicts") or {}
            compiled["phonemes_path"] = bank_manifest.get("phonemes_path")
            compiled["phonemes_variance_path"] = bank_manifest.get("phonemes_variance_path")
            compiled["languages_path"] = bank_manifest.get("languages_path")
            compiled["zh_dict_path"] = bank_manifest.get("zh_dict_path")
            compiled["linguistic_dur"] = bank_manifest.get("linguistic_dur")
            compiled["dur_model"] = bank_manifest.get("dur_model")
            compiled["phonemes_dur_path"] = bank_manifest.get("phonemes_dur_path")
            compiled["linguistic_pitch"] = bank_manifest.get("linguistic_pitch")
            compiled["pitch_model"] = bank_manifest.get("pitch_model")
            compiled["phonemes_pitch_path"] = bank_manifest.get("phonemes_pitch_path")
            compiled["linguistic_variance"] = bank_manifest.get("linguistic_variance")
            compiled["variance_model"] = bank_manifest.get("variance_model")
            compiled["speakers"] = bank_manifest.get("speakers") or []
            compiled["missing_speaker_embeds"] = bool(bank_manifest.get("missing_speaker_embeds", False))
            compiled["hidden_size"] = bank_manifest.get("hidden_size", 256)
            compiled["max_depth"] = bank_manifest.get("max_depth", 0.3)
            endpoint = f"{worker_url.rstrip('/')}/synthesize"
            err_label = "AI 人声推理"
            try:
                response = httpx.post(
                    endpoint,
                    json=compiled,
                    timeout=90.0,
                    follow_redirects=False,
                    trust_env=False,
                )
            except httpx.RequestError as exc:
                raise VoiceWorkerError(f"无法连接本地人声推理服务: {exc}") from exc
            if response.status_code != 200:
                detail = response.text[:200]
                raise VoiceWorkerError(f"{err_label}失败（HTTP {response.status_code}）: {detail}")
            tmp_path = cache_dir / f".{phrase['hash']}.{os.getpid()}.tmp"
            tmp_path.write_bytes(response.content)
            tmp_path.replace(wav_path)
            already_cached = True

        results.append({
            "id": phrase["id"],
            "index": phrase["index"],
            "start_tick": phrase["start_tick"],
            "end_tick": phrase["end_tick"],
            "start_sec": phrase["start_sec"],
            "end_sec": phrase["end_sec"],
            "hash": phrase["hash"],
            "text_preview": phrase["text_preview"],
            "cached": already_cached,
            "audio_url": f"/api/vocal-cache/{phrase['hash']}.wav" if already_cached else None,
        })
    return results
