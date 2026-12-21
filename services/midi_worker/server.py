"""Local HTTP inference sidecar for Metacreation/MIDI-GPT."""

from __future__ import annotations

import argparse
import gc
import json
import re
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

import torch
from midigpt import Bar, Note, Score, Track
from midigpt.inference import (
    GenerationRequest,
    InferenceConfig,
    InferenceEngine,
    RequestValidationError,
    TrackPrompt,
)

PPQ = 480
MAX_BODY_BYTES = 4 * 1024 * 1024
PITCHES = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
STYLE_GENRE_PREFERENCES = {
    "pop": ("pop",),
    "lofi": ("hip-hop", "jazz", "pop"),
    "jazz": ("jazz", "blues"),
    "rock": ("rock", "metal", "punk"),
    "ambient": ("soundtrack", "classical"),
    "cinematic": ("soundtrack", "classical"),
}
STATIC_MODEL_CAPABILITIES = {
    "prism_medium": {
        "model_dim_options": [4, 8, 12, 16],
        "supported_meters": [[3, 4], [4, 4], [6, 8]],
        "controls": {"density": True, "genre": True, "key_signature": True, "temperature": True, "remix": True},
    },
    "yellow_small": {
        "model_dim_options": [4, 8],
        "supported_meters": [[3, 4], [4, 4], [6, 8]],
        "controls": {"density": True, "genre": False, "key_signature": False, "temperature": True, "remix": False},
    },
}


def musiccraft_key_to_id(key: str, mode: str) -> int:
    """Map a musicCraft key + mode to MIDI-GPT key_signature id (0..23, or 24 if unknown)."""
    if not isinstance(key, str) or not key or key[0] not in PITCHES or mode not in ("major", "minor"):
        return 24
    accidental = {"": 0, "#": 1, "b": -1}.get(key[1:])
    if accidental is None:
        return 24
    pitch_class = (PITCHES[key[0]] + accidental) % 12
    return pitch_class + (12 if mode == "minor" else 0)


def map_style_to_genre(style: str, available_genres: list[str]) -> str | None:
    """Map a musicCraft style onto a checkpoint's canonical genre list."""
    if not available_genres:
        return None
    available = set(available_genres)
    for candidate in STYLE_GENRE_PREFERENCES.get(style, (style,)):
        if candidate in available:
            return candidate
    return None


def _parse_time_signatures(raw_ts: list) -> list[list[int]]:
    out: list[list[int]] = []
    for entry in raw_ts:
        if isinstance(entry, str) and "/" in entry:
            n, d = entry.split("/", 1)
            out.append([int(n), int(d)])
        elif isinstance(entry, (list, tuple)) and len(entry) == 2:
            out.append([int(entry[0]), int(entry[1])])
    return out


@dataclass(frozen=True)
class ModelCapabilities:
    model_dim_options: list[int]
    supported_meters: list[list[int]]
    genres: list[str]
    attr_sizes: dict[str, int]
    attr_levels: dict[str, str]
    attr_track_types: dict[str, str]
    controls: dict[str, bool]


class WorkerState:
    def __init__(self, model_name: str, device: str, idle_unload_seconds: float) -> None:
        self.model_name = model_name
        self.device = device
        self.idle_unload_seconds = idle_unload_seconds
        self.infer_lock = threading.Lock()
        self.engine: InferenceEngine | None = None
        self.capabilities: ModelCapabilities | None = None
        self.last_used = time.monotonic()
        self._stop_event = threading.Event()
        self._watchdog: threading.Thread | None = None
        if self.idle_unload_seconds > 0:
            self._watchdog = threading.Thread(target=self._idle_loop, daemon=True)
            self._watchdog.start()

    def close(self) -> None:
        self._stop_event.set()
        if self._watchdog is not None:
            self._watchdog.join(timeout=2.0)
        if self.infer_lock.acquire(timeout=2.0):
            try:
                self._unload_locked()
            finally:
                self.infer_lock.release()

    def resolved_device(self) -> str:
        if self.device != "auto":
            return self.device
        return "cuda" if torch.cuda.is_available() else "cpu"

    def _static_capabilities(self) -> dict[str, Any]:
        if self.capabilities is not None:
            return {
                "model_dim_options": self.capabilities.model_dim_options,
                "supported_meters": self.capabilities.supported_meters,
                "genres": self.capabilities.genres,
                "controls": self.capabilities.controls,
            }
        preset = STATIC_MODEL_CAPABILITIES.get(
            self.model_name,
            {
                "model_dim_options": [4, 8],
                "supported_meters": [[3, 4], [4, 4], [6, 8]],
                "controls": {"density": True, "genre": False, "key_signature": False, "temperature": True, "remix": False},
            },
        )
        return {**preset, "genres": []}

    def health_payload(self) -> dict[str, Any]:
        device = self.resolved_device()
        vram_alloc = vram_reserved = vram_total = 0.0
        if device.startswith("cuda") and torch.cuda.is_available():
            vram_alloc = round(torch.cuda.memory_allocated() / (1024 * 1024), 1)
            vram_reserved = round(torch.cuda.memory_reserved() / (1024 * 1024), 1)
            vram_total = round(torch.cuda.get_device_properties(0).total_memory / (1024 * 1024), 1)
        caps = self._static_capabilities()
        return {
            "ok": True,
            "model": self.model_name,
            "loaded": self.engine is not None,
            "busy": self.infer_lock.locked(),
            "device": device,
            "vram_allocated_mb": vram_alloc,
            "vram_reserved_mb": vram_reserved,
            "vram_total_mb": vram_total,
            "idle_unload_seconds": self.idle_unload_seconds,
            **caps,
        }

    def _ensure_loaded_locked(self) -> tuple[InferenceEngine, ModelCapabilities]:
        if self.engine is None or self.capabilities is None:
            device = self.resolved_device()
            engine = InferenceEngine.from_pretrained(self.model_name, device=device)
            ec = engine._tokenizer._vocab.config()
            ec_dict = json.loads(ec.to_json())
            num_bars_map = sorted(int(x) for x in (ec_dict.get("num_bars_map") or [4, 8]))
            supported_meters = _parse_time_signatures(ec_dict.get("time_signatures") or []) or [[4, 4]]
            genre_grouping = getattr(ec, "genre_grouping", None)
            genres = (
                [genre_grouping.decode(i) for i in range(genre_grouping.num_genres())]
                if genre_grouping is not None
                else []
            )
            attr_sizes = {k: int(v) for k, v in engine._analyzer.attribute_sizes().items()}
            attr_levels = dict(engine._analyzer.attribute_levels())
            attr_track_types = dict(engine._analyzer.attribute_track_types())
            has_density = any(
                name in attr_sizes
                for name in ("bar_note_density", "note_density", "silence_proportion", "bar_max_polyphony", "max_polyphony")
            )
            td_types = {d.get("type") for d in (ec_dict.get("token_domains") or [])}
            controls = {
                "density": has_density,
                "genre": bool(genres),
                "key_signature": "key_signature" in attr_sizes,
                "temperature": True,
                "remix": "TimeAbsolutePos" in td_types and "NoteOnset" in td_types,
            }
            self.engine = engine
            self.capabilities = ModelCapabilities(
                model_dim_options=num_bars_map,
                supported_meters=supported_meters,
                genres=genres,
                attr_sizes=attr_sizes,
                attr_levels=attr_levels,
                attr_track_types=attr_track_types,
                controls=controls,
            )
        self.last_used = time.monotonic()
        return self.engine, self.capabilities

    def _unload_locked(self) -> None:
        if self.engine is None:
            return
        self.engine = None
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
            torch.cuda.ipc_collect()

    def _idle_loop(self) -> None:
        interval = min(5.0, max(0.25, self.idle_unload_seconds / 4.0))
        while not self._stop_event.wait(interval):
            if self.engine is None:
                continue
            if time.monotonic() - self.last_used < self.idle_unload_seconds:
                continue
            if self.infer_lock.acquire(blocking=False):
                try:
                    if self.engine is not None and time.monotonic() - self.last_used >= self.idle_unload_seconds:
                        self._unload_locked()
                finally:
                    self.infer_lock.release()


def _density_attributes(
    caps: ModelCapabilities,
    is_drum: bool,
    density: str,
    target_bars: list[int],
    *,
    is_vocal: bool = False,
) -> tuple[dict[str, int], dict[int, dict[str, int]]]:
    track_attrs: dict[str, int] = {}
    bar_attrs: dict[int, dict[str, int]] = {}
    eff_density = "medium" if (is_vocal and not is_drum and density == "auto") else density
    if eff_density == "auto":
        return track_attrs, bar_attrs

    def assign(name: str, ratio_by_density: dict[str, float]) -> None:
        if name not in caps.attr_sizes:
            return
        allowed_type = caps.attr_track_types.get(name, "both")
        my_type = "drum" if is_drum else "melodic"
        if allowed_type not in ("both", my_type):
            return
        size = caps.attr_sizes[name]
        val = max(0, min(size - 1, round((size - 1) * ratio_by_density[eff_density])))
        if caps.attr_levels.get(name) == "bar":
            for bar_idx in target_bars:
                bar_attrs.setdefault(bar_idx, {})[name] = val
        else:
            track_attrs[name] = val

    if is_drum:
        assign("bar_note_density", {"low": 0.25, "medium": 0.5, "high": 0.85})
        assign("note_density", {"low": 0.25, "medium": 0.5, "high": 0.85})
        assign("silence_proportion", {"low": 0.40, "medium": 0.30, "high": 0.05})
    elif is_vocal:
        # Favor singable monophonic vocal lines over dense polyphonic accompaniment.
        assign("bar_max_polyphony", {"low": 0.0, "medium": 0.0, "high": 0.0})
        assign("max_polyphony", {"low": 0.0, "medium": 0.0, "high": 0.0})
        assign("silence_proportion", {"low": 0.55, "medium": 0.25, "high": 0.08})
    else:
        assign("bar_max_polyphony", {"low": 0.15, "medium": 0.35, "high": 0.65})
        assign("max_polyphony", {"low": 0.15, "medium": 0.35, "high": 0.65})
        assign("silence_proportion", {"low": 0.40, "medium": 0.30, "high": 0.05})
    return track_attrs, bar_attrs


def _extract_bar_notes_480(
    score: Score,
    track_index: int,
    bar_pairs: list[tuple[int, int]],
    bar_ticks: int,
    score_length_ticks: int,
    *,
    min_duration: int = 1,
    max_duration: int | None = None,
) -> list[dict[str, int]]:
    out: list[dict[str, int]] = []
    track = score.tracks[track_index]
    max_local_onset = max(0, bar_ticks - max(1, min_duration))
    for local_bar, global_bar in bar_pairs:
        if local_bar >= len(track.bars):
            continue
        for note in track.bars[local_bar].notes:
            onset = int(note.onset_ticks) + int(getattr(note, "delta", 0))
            local_onset = max(0, min(max_local_onset, onset))
            global_tick = global_bar * bar_ticks + local_onset
            if global_tick >= score_length_ticks:
                continue
            raw_dur = int(note.duration_ticks)
            capped = min(raw_dur, max_duration) if max_duration is not None else raw_dur
            duration = max(min_duration, min(capped, score_length_ticks - global_tick))
            out.append(
                {
                    "pitch": max(0, min(127, int(note.pitch))),
                    "tick": global_tick,
                    "duration": duration,
                    "velocity": max(1, min(127, int(note.velocity) or 80)),
                }
            )
    out.sort(key=lambda item: (item["tick"], item["pitch"]))
    return out


class WorkerServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], state: WorkerState) -> None:
        self.state = state
        super().__init__(address, WorkerHandler)


class WorkerHandler(BaseHTTPRequestHandler):
    server: WorkerServer

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        host = self.headers.get("Host", "").lower()
        if not re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?", host):
            self.send_error(403)
            return False
        if self.headers.get("Origin") is not None:
            self.send_error(403)
            return False
        return True

    def send_json(self, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def read_json(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length < 0 or length > MAX_BODY_BYTES:
            self.send_json(413 if length > MAX_BODY_BYTES else 400, {"error": "请求大小超出限制。"})
            return None
        raw = self.rfile.read(length) if length else b"{}"
        if len(raw) != length and length > 0:
            self.send_json(400, {"error": "请求内容不完整。"})
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self.send_json(400, {"error": "请求必须是有效的 UTF-8 JSON。"})
            return None
        if not isinstance(data, dict):
            self.send_json(400, {"error": "请求体必须是 JSON 对象。"})
            return None
        return data

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/health":
            self.send_json(200, self.server.state.health_payload())
            return
        self.send_json(404, {"error": "接口不存在。"})

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path == "/unload":
            if not self.server.state.infer_lock.acquire(blocking=False):
                self.send_json(429, {"error": "本地 MIDI-GPT 正在执行推理任务，请稍候重试。", "busy": True})
                return
            try:
                self.server.state._unload_locked()
            finally:
                self.server.state.infer_lock.release()
            self.send_json(200, self.server.state.health_payload())
            return

        if path not in ("/generate", "/infill", "/compose"):
            self.send_json(404, {"error": "接口不存在。"})
            return

        payload = self.read_json()
        if payload is None:
            return
        if not self.server.state.infer_lock.acquire(blocking=False):
            self.send_json(429, {"error": "本地 MIDI-GPT 正在执行推理任务，请稍候重试。", "busy": True})
            return
        try:
            if path == "/generate":
                status, resp = self._handle_generate(payload)
            else:
                status, resp = self._handle_compose(payload, default_mode="infill")
            self.server.state.last_used = time.monotonic()
        except RequestValidationError as exc:
            status, resp = 422, {"error": f"本地模型参数校验失败：{exc}"}
        except ValueError as exc:
            status, resp = 422, {"error": str(exc)}
        except RuntimeError as exc:
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            status, resp = 500, {"error": f"本地模型推理异常：{exc}"}
        finally:
            self.server.state.infer_lock.release()
        self.send_json(status, resp)

    def _parse_plan_and_options(
        self, payload: dict[str, Any]
    ) -> tuple[dict[str, Any], float, str, dict[str, str], dict[str, Any] | None, int]:
        plan = payload.get("plan")
        if not isinstance(plan, dict):
            raise ValueError("缺少有效的 plan 对象。")
        tempo = plan.get("tempo")
        bars = plan.get("bars")
        meter = plan.get("meter")
        key = plan.get("key")
        mode = plan.get("mode")
        style = plan.get("style", "pop")
        if type(tempo) is not int or not 40 <= tempo <= 220:
            raise ValueError("tempo 必须是 40–220 的整数。")
        if type(bars) is not int or not 1 <= bars <= 32:
            raise ValueError("bars 必须是 1–32 的整数。")
        if not isinstance(meter, list) or len(meter) != 2 or any(type(x) is not int or x <= 0 for x in meter):
            raise ValueError("meter 格式无效。")
        if not isinstance(key, str) or mode not in ("major", "minor"):
            raise ValueError("调性格式无效。")
        if not isinstance(style, str):
            raise ValueError("style 格式无效。")

        options = payload.get("options") or {}
        if not isinstance(options, dict):
            raise ValueError("options 必须是 JSON 对象。")
        raw_temp = options.get("temperature", 1.0)
        if isinstance(raw_temp, bool) or not isinstance(raw_temp, (int, float)) or not 0.1 <= float(raw_temp) <= 2.0:
            raise ValueError("temperature 必须在 0.1–2.0 之间。")
        density = options.get("density", "auto")
        if density not in ("auto", "low", "medium", "high"):
            raise ValueError("density 必须是 auto、low、medium 或 high。")
        raw_track_density = options.get("track_density") or {}
        if not isinstance(raw_track_density, dict):
            raise ValueError("track_density 必须是 JSON 对象。")
        track_density: dict[str, str] = {}
        for role, level in raw_track_density.items():
            if not isinstance(role, str) or level not in ("auto", "low", "medium", "high"):
                raise ValueError("track_density 包含无效的轨道密度配置。")
            track_density[role] = level

        raw_remix = options.get("remix")
        remix: dict[str, Any] | None = None
        if raw_remix is not None:
            if not isinstance(raw_remix, dict):
                raise ValueError("remix 必须是 JSON 对象。")
            amount = raw_remix.get("amount")
            if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not 0.0 < float(amount) <= 1.0:
                raise ValueError("remix.amount 必须在 (0, 1] 之间。")
            remix_mode = raw_remix.get("mode", "pitch")
            if remix_mode not in ("pitch", "full"):
                raise ValueError("remix.mode 必须是 pitch 或 full。")
            remix = {"amount": float(amount), "mode": remix_mode}

        seed = options.get("seed", -1)
        if type(seed) is not int:
            raise ValueError("seed 必须是整数。")
        return plan, float(raw_temp), density, track_density, remix, seed

    def _handle_generate(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        plan, temperature, density, track_density, _remix, seed = self._parse_plan_and_options(payload)
        tracks_in = payload.get("tracks")
        if not isinstance(tracks_in, list) or not tracks_in:
            raise ValueError("tracks 必须是非空列表。")
        for item in tracks_in:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("role"), str)
                or not item["role"]
                or type(item.get("program")) is not int
                or not 0 <= item["program"] <= 127
                or type(item.get("is_drum")) is not bool
                or type(item.get("is_vocal", False)) is not bool
            ):
                raise ValueError("轨道参数格式无效。")

        engine, caps = self.server.state._ensure_loaded_locked()
        num, den = plan["meter"]
        if [num, den] not in caps.supported_meters:
            return 422, {"error": f"当前本地模型不支持拍号 {num}/{den}。"}

        bars = plan["bars"]
        max_dim = max(caps.model_dim_options)
        if bars <= max_dim:
            padded_bars = min(d for d in caps.model_dim_options if d >= bars)
            model_dim = padded_bars
        else:
            padded_bars = bars
            model_dim = max_dim

        beat_len = 4.0 * num / den
        bar_ticks = num * PPQ * 4 // den
        score_length_ticks = bars * bar_ticks

        mg_tracks = [
            Track(
                bars=[Bar(notes=[], ts_numerator=num, ts_denominator=den, beat_length=beat_len) for _ in range(padded_bars)],
                instrument=item["program"],
                track_type="drum" if item["is_drum"] else "melodic",
            )
            for item in tracks_in
        ]
        score = Score(tracks=mg_tracks, resolution=PPQ, tempo=round(60_000_000 / plan["tempo"]))

        key_id = musiccraft_key_to_id(plan["key"], plan["mode"])
        target_bars = list(range(padded_bars))
        prompts: list[TrackPrompt] = []
        for idx, item in enumerate(tracks_in):
            eff_density = track_density.get(item["role"], density)
            is_vocal = bool(item.get("is_vocal", False))
            t_attrs, b_attrs = _density_attributes(caps, item["is_drum"], eff_density, target_bars, is_vocal=is_vocal)
            if not item["is_drum"] and "key_signature" in caps.attr_sizes and key_id < 24:
                t_attrs["key_signature"] = key_id
            prompts.append(
                TrackPrompt(
                    id=idx,
                    bars=target_bars,
                    autoregressive=True,
                    attributes=t_attrs,
                    bar_attributes=b_attrs,
                )
            )

        piece_controls: dict[str, Any] = {}
        genre = map_style_to_genre(plan.get("style", "pop"), caps.genres)
        if genre is not None:
            piece_controls["genre"] = genre

        req = GenerationRequest(
            tracks=prompts,
            config=InferenceConfig(
                model_dim=model_dim,
                bars_per_step=0,
                tracks_per_step=0,
                mask_mode="auto",
                temperature=temperature,
                seed=seed,
            ),
            controls=piece_controls,
        )
        t0 = time.perf_counter()
        result_480 = engine.session(score, req).run().resample(PPQ)
        elapsed_ms = round((time.perf_counter() - t0) * 1000)

        bar_pairs = [(b, b) for b in range(bars)]
        tracks_out = [
            {
                "role": item["role"],
                "notes": _extract_bar_notes_480(
                    result_480,
                    idx,
                    bar_pairs,
                    bar_ticks,
                    score_length_ticks,
                    min_duration=(PPQ // 2) if item.get("is_vocal") else 1,
                    max_duration=bar_ticks if item.get("is_vocal") else None,
                ),
            }
            for idx, item in enumerate(tracks_in)
        ]
        return 200, {"model": self.server.state.model_name, "tracks": tracks_out, "timing_ms": elapsed_ms}

    def _handle_compose(self, payload: dict[str, Any], *, default_mode: str = "infill") -> tuple[int, dict[str, Any]]:
        plan, temperature, density, track_density, remix, seed = self._parse_plan_and_options(payload)
        mode = payload.get("mode", default_mode)
        if mode not in ("infill", "track_ar", "extend_ar"):
            raise ValueError("不支持的编曲模式。")
        tracks_in = payload.get("tracks")
        if not isinstance(tracks_in, list) or not tracks_in:
            raise ValueError("tracks 必须是非空列表。")

        bars = plan["bars"]
        raw_target_bars = payload.get("target_bars")
        if mode == "extend_ar":
            old_bars = payload.get("old_bars")
            if old_bars is None and isinstance(raw_target_bars, list) and raw_target_bars:
                if any(type(b) is not int for b in raw_target_bars):
                    raise ValueError("target_bars 无效。")
                old_bars = min(raw_target_bars)
            if type(old_bars) is not int or not 1 <= old_bars < bars:
                raise ValueError("extend_ar 必须提供有效的 old_bars（1 <= old_bars < bars）。")
            target_bars = list(range(old_bars, bars))
            if raw_target_bars is not None and (
                not isinstance(raw_target_bars, list)
                or any(type(b) is not int for b in raw_target_bars)
                or sorted(set(raw_target_bars)) != target_bars
            ):
                raise ValueError("extend_ar 的 target_bars 必须覆盖续写区间。")
        elif mode == "track_ar":
            old_bars = 0
            target_bars = list(range(bars))
        else:
            old_bars = 0
            if (
                not isinstance(raw_target_bars, list)
                or not raw_target_bars
                or any(type(b) is not int or not 0 <= b < bars for b in raw_target_bars)
            ):
                raise ValueError("target_bars 无效。")
            target_bars = sorted(set(raw_target_bars))

        for item in tracks_in:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("role"), str)
                or not item["role"]
                or type(item.get("program")) is not int
                or not 0 <= item["program"] <= 127
                or type(item.get("is_drum")) is not bool
                or type(item.get("target")) is not bool
                or type(item.get("ignore")) is not bool
                or type(item.get("is_vocal", False)) is not bool
                or not isinstance(item.get("notes"), list)
            ):
                raise ValueError("轨道参数格式无效。")

        if not any(item["target"] and not item["ignore"] for item in tracks_in):
            raise ValueError("至少需要一条有效的重绘目标轨道。")

        engine, caps = self.server.state._ensure_loaded_locked()
        num, den = plan["meter"]
        if [num, den] not in caps.supported_meters:
            return 422, {"error": f"当前本地模型不支持拍号 {num}/{den}。"}

        max_dim = max(caps.model_dim_options)
        min_dim = min(caps.model_dim_options)
        if mode == "infill":
            first_bar = target_bars[0]
            last_bar = target_bars[-1]
            span = last_bar - first_bar + 1
            if span > max_dim:
                return 422, {"error": f"单次重绘跨度（{span} 小节）超出模型窗口上限（{max_dim} 小节），请缩窄选区。"}
            if bars < min_dim:
                win_size = min_dim
                window_start = 0
            else:
                candidates = [d for d in caps.model_dim_options if span <= d <= bars]
                if candidates:
                    win_size = max(candidates)
                    window_start = max(0, min(first_bar - (win_size - span) // 2, bars - win_size))
                else:
                    win_size = min(d for d in caps.model_dim_options if d >= span)
                    window_start = 0
            model_dim = win_size
            window_end = min(bars, window_start + win_size)
        else:
            window_start = 0
            window_end = old_bars if mode == "extend_ar" else bars
            if bars <= max_dim:
                win_size = min(d for d in caps.model_dim_options if d >= bars)
                model_dim = win_size
            else:
                win_size = bars
                model_dim = max_dim

        beat_len = 4.0 * num / den
        bar_ticks = num * PPQ * 4 // den
        score_length_ticks = bars * bar_ticks

        mg_tracks: list[Track] = []
        has_target_notes: list[bool] = []
        local_targets = [b - window_start for b in target_bars]
        local_target_set = set(local_targets)

        for item in tracks_in:
            bar_notes: list[list[Note]] = [[] for _ in range(win_size)]
            skip_existing = mode == "track_ar" and item["target"]
            if not item["ignore"] and not skip_existing:
                for note in item["notes"]:
                    if not isinstance(note, dict):
                        raise ValueError("音符数据格式无效。")
                    try:
                        raw_tick = note["tick"]
                        raw_dur = note["duration"]
                        raw_pitch = note["pitch"]
                        raw_vel = note["velocity"]
                        if any(isinstance(v, bool) for v in (raw_tick, raw_dur, raw_pitch, raw_vel)):
                            raise ValueError("音符字段不能为布尔值。")
                        tick = int(raw_tick)
                        dur = max(1, int(raw_dur))
                        pitch = max(0, min(127, int(raw_pitch)))
                        velocity = max(1, min(127, int(raw_vel)))
                    except (KeyError, TypeError, ValueError) as exc:
                        raise ValueError("音符数据格式无效。") from exc
                    bar_idx = tick // bar_ticks
                    if window_start <= bar_idx < window_end:
                        local_onset = tick % bar_ticks
                        bar_notes[bar_idx - window_start].append(
                            Note(
                                pitch=pitch,
                                velocity=velocity,
                                onset_ticks=local_onset,
                                duration_ticks=dur,
                            )
                        )
            has_target_notes.append(any(bool(bar_notes[b]) for b in local_target_set if b < len(bar_notes)))
            mg_tracks.append(
                Track(
                    bars=[
                        Bar(notes=notes, ts_numerator=num, ts_denominator=den, beat_length=beat_len)
                        for notes in bar_notes
                    ],
                    instrument=item["program"],
                    track_type="drum" if item["is_drum"] else "melodic",
                )
            )
        score = Score(tracks=mg_tracks, resolution=PPQ, tempo=round(60_000_000 / plan["tempo"]))

        key_id = musiccraft_key_to_id(plan["key"], plan["mode"])
        prompts: list[TrackPrompt] = []
        any_remix = False
        prompt_bars = (
            list(range(win_size))
            if mode == "track_ar"
            else list(range(old_bars, win_size))
            if mode == "extend_ar"
            else local_targets
        )

        for idx, item in enumerate(tracks_in):
            if item["ignore"]:
                prompts.append(TrackPrompt(id=idx, bars=[], ignore=True))
            elif item["target"]:
                eff_density = track_density.get(item["role"], density)
                is_vocal = bool(item.get("is_vocal", False))
                t_attrs, b_attrs = _density_attributes(caps, item["is_drum"], eff_density, prompt_bars, is_vocal=is_vocal)
                if not item["is_drum"] and "key_signature" in caps.attr_sizes and key_id < 24:
                    t_attrs["key_signature"] = key_id
                tp_controls: dict[str, Any] = {}
                if mode == "infill" and remix is not None and caps.controls.get("remix") and has_target_notes[idx]:
                    tp_controls["remix"] = remix
                    any_remix = True
                prompts.append(
                    TrackPrompt(
                        id=idx,
                        bars=prompt_bars,
                        autoregressive=mode != "infill",
                        attributes=t_attrs,
                        bar_attributes=b_attrs,
                        controls=tp_controls,
                    )
                )
            else:
                prompts.append(TrackPrompt(id=idx, bars=[], ignore=False))

        piece_controls: dict[str, Any] = {}
        genre = map_style_to_genre(plan.get("style", "pop"), caps.genres)
        if genre is not None:
            piece_controls["genre"] = genre

        req = GenerationRequest(
            tracks=prompts,
            config=InferenceConfig(
                model_dim=model_dim,
                bars_per_step=win_size if mode == "infill" else 0,
                tracks_per_step=1 if any_remix else 0,
                mask_mode="auto",
                temperature=temperature,
                seed=seed,
            ),
            controls=piece_controls,
        )
        t0 = time.perf_counter()
        result_480 = engine.session(score, req).run().resample(PPQ)
        elapsed_ms = round((time.perf_counter() - t0) * 1000)

        bar_pairs = [(b - window_start, b) for b in target_bars]
        tracks_out = [
            {
                "role": item["role"],
                "notes": _extract_bar_notes_480(
                    result_480,
                    idx,
                    bar_pairs,
                    bar_ticks,
                    score_length_ticks,
                    min_duration=(PPQ // 2) if item.get("is_vocal") else 1,
                    max_duration=bar_ticks if item.get("is_vocal") else None,
                ),
            }
            for idx, item in enumerate(tracks_in)
            if item["target"]
        ]
        return 200, {
            "model": self.server.state.model_name,
            "mode": mode,
            "target_bars": target_bars,
            "tracks": tracks_out,
            "timing_ms": elapsed_ms,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description="运行 musicCraft 本地 MIDI-GPT 推理侧车")
    parser.add_argument("--host", choices=("127.0.0.1", "localhost"), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8010)
    parser.add_argument("--model", default="prism_medium")
    parser.add_argument("--device", choices=("auto", "cuda", "cpu"), default="auto")
    parser.add_argument("--idle-unload-seconds", type=float, default=300.0)
    args = parser.parse_args()

    state = WorkerState(args.model, args.device, max(0.0, args.idle_unload_seconds))
    try:
        with WorkerServer((args.host, args.port), state) as server:
            print(
                f"midi_worker: http://{args.host}:{server.server_port} "
                f"(model={args.model}, device={state.resolved_device()}, idle_unload={args.idle_unload_seconds}s)",
                flush=True,
            )
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
    finally:
        state.close()


if __name__ == "__main__":
    main()
