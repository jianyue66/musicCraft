"""Client and score-merging helpers for the local MIDI-GPT sidecar service."""

from __future__ import annotations

import copy
import os
import subprocess
import time
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .midi import INSTRUMENTS, PPQ, MusicScore, Note, Track, arrange
from .planner import MAX_NOTES_PER_TRACK, MusicPlan
from .voice import enforce_vocal_monophony, normalize_ai_vocal_notes

LOCAL_MIDI_SETTING = "local_midi"
DEFAULT_LOCAL_MIDI_URL = "http://127.0.0.1:8010"
DEFAULT_LOCAL_MIDI_TIMEOUT = 90.0
MIN_LOCAL_MIDI_TIMEOUT = 1.0
MAX_LOCAL_MIDI_TIMEOUT = 600.0


class LocalMidiError(Exception):
    """Base error for local MIDI-GPT sidecar failures with user-safe messages."""


class LocalMidiDisabledError(LocalMidiError):
    """Local MIDI-GPT engine is not enabled."""


class LocalMidiUnavailableError(LocalMidiError):
    """Local MIDI-GPT sidecar cannot be reached or is unavailable."""


class LocalMidiTimeoutError(LocalMidiError):
    """Local MIDI-GPT sidecar timed out."""


class LocalMidiBusyError(LocalMidiError):
    """Local MIDI-GPT sidecar is currently executing another GPU task."""


class LocalMidiValidationError(LocalMidiError):
    """Request parameters or generated notes failed validation."""


class LocalMidiBadGatewayError(LocalMidiError):
    """Local MIDI-GPT sidecar returned an unexpected or invalid response."""


VALID_DENSITY_LEVELS = ("auto", "low", "medium", "high")


def validate_generation_options(
    raw: object,
    *,
    allowed_keys: set[str] | frozenset[str],
    allowed_track_roles: list[str] | tuple[str, ...] | set[str] | None = None,
    allow_remix: bool = False,
    error_cls: type[Exception] = ValueError,
) -> dict[str, Any]:
    """Validate optional inference controls shared across planner, editing, and HTTP APIs."""
    if not isinstance(raw, dict):
        raise error_cls("推理参数必须是 JSON 对象。")
    unexpected = set(raw) - set(allowed_keys)
    if unexpected:
        raise error_cls(f"包含不支持的推理参数：{', '.join(sorted(unexpected))}。")

    options: dict[str, Any] = {}
    if raw.get("density") is not None:
        density = raw["density"]
        if density not in VALID_DENSITY_LEVELS:
            raise error_cls("density 必须是 auto、low、medium 或 high。")
        options["density"] = density

    if raw.get("track_density") is not None:
        td = raw["track_density"]
        if not isinstance(td, dict):
            raise error_cls("track_density 必须是 JSON 对象。")
        valid_roles = None if allowed_track_roles is None else set(allowed_track_roles)
        for role, level in td.items():
            if not isinstance(role, str) or not role or level not in VALID_DENSITY_LEVELS:
                raise error_cls("track_density 必须使用有效的轨道与密度等级。")
            if valid_roles is not None and role not in valid_roles:
                raise error_cls("track_density 必须仅针对目标轨道并指定有效密度等级。")
        options["track_density"] = dict(td)

    if raw.get("temperature") is not None:
        temp = raw["temperature"]
        if (
            isinstance(temp, bool)
            or not isinstance(temp, (int, float))
            or not isfinite(float(temp))
            or not 0.1 <= float(temp) <= 2.0
        ):
            raise error_cls("temperature 必须在 0.1–2.0 之间。")
        options["temperature"] = float(temp)

    if raw.get("seed") is not None:
        seed = raw["seed"]
        if type(seed) is not int:
            raise error_cls("seed 必须是整数。")
        options["seed"] = seed

    if allow_remix and raw.get("remix") is not None:
        remix = raw["remix"]
        if not isinstance(remix, dict) or set(remix) - {"amount", "mode"} or "amount" not in remix:
            raise error_cls("remix 格式无效。")
        amount = remix["amount"]
        if (
            isinstance(amount, bool)
            or not isinstance(amount, (int, float))
            or not isfinite(float(amount))
            or not 0.0 < float(amount) <= 1.0
        ):
            raise error_cls("remix.amount 必须在 (0, 1] 之间。")
        mode = remix.get("mode", "pitch")
        if mode not in ("pitch", "full"):
            raise error_cls("remix.mode 必须是 pitch 或 full。")
        options["remix"] = {"amount": float(amount), "mode": mode}

    return options


def validate_local_midi_url(base_url: object) -> str:
    """Validate that the local MIDI-GPT URL points strictly to loopback HTTP."""
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError("请填写本地 MIDI-GPT 服务地址。")
    raw = base_url.strip()
    try:
        url = httpx.URL(raw)
    except (httpx.InvalidURL, UnicodeError):
        raise ValueError("本地 MIDI-GPT 地址格式无效。") from None
    if (
        url.scheme != "http"
        or url.host not in {"127.0.0.1", "localhost", "::1"}
        or url.userinfo
        or "?" in raw
        or "#" in raw
        or url.query
        or url.fragment
        or "%" in url.raw_host.decode()
        or (url.port is not None and not 0 < url.port <= 65535)
        or ".." in raw.split("/")
        or ".." in url.path.split("/")
    ):
        raise ValueError("本地 MIDI-GPT 地址仅允许不含凭据、参数或片段的本机回环 HTTP 地址。")
    return str(url).rstrip("/")


def bars_for_timeline_range(plan: dict, start_tick: int, end_tick: int, ppq: int = PPQ) -> tuple[int, int, int]:
    """Convert a 0-based [start_tick, end_tick) selection into inclusive 0-based bar indices."""
    if type(start_tick) is not int or type(end_tick) is not int or type(ppq) is not int:
        raise ValueError("时间选区刻度必须是整数。")
    if ppq <= 0:
        raise ValueError("无效的 PPQ 设置。")
    meter = plan["meter"]
    bar_ticks = int(meter[0]) * ppq * 4 // int(meter[1])
    length_ticks = int(plan["bars"]) * bar_ticks
    if not (0 <= start_tick < end_tick <= length_ticks):
        raise ValueError("时间选区超出乐谱范围，或起止位置相同。")
    first_bar = start_tick // bar_ticks
    last_bar = (end_tick - 1) // bar_ticks
    return first_bar, last_bar, bar_ticks


def _note_int(raw: dict, key: str) -> int:
    value = raw[key]
    if isinstance(value, bool):
        raise ValueError("音符字段不能为布尔值。")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError("音符字段必须是整数。")
    if not isinstance(value, (int, float)):
        raise ValueError("音符字段必须是整数。")
    return int(value)


def merge_infilled_score(
    score: dict,
    generated_by_role: dict[str, list[dict]],
    range_start: int,
    range_end: int,
    *,
    bar_ticks: int | None = None,
) -> dict:
    """Replace notes inside [range_start, range_end) on target tracks while preserving everything else."""
    merged = copy.deepcopy(score)
    ppq = int(merged.get("ppq", PPQ))
    eff_bar_ticks = int(bar_ticks) if bar_ticks is not None else ppq * 4
    length_ticks = int(merged["length_ticks"])
    effective_end = min(range_end, length_ticks)

    for track in merged["tracks"]:
        role = track.get("role", "")
        if role not in generated_by_role:
            continue
        is_vocal = (track.get("instrument") or role) == "vocal"

        kept_notes: list[dict] = []
        existing_ids: set[str] = set()
        for note in track["notes"]:
            tick = int(note["tick"])
            duration = int(note["duration"])
            if tick < range_start:
                if tick + duration > range_start:
                    note["duration"] = max(1, range_start - tick)
                kept_notes.append(note)
                existing_ids.add(str(note.get("id", "")))
            elif tick >= range_end:
                kept_notes.append(note)
                existing_ids.add(str(note.get("id", "")))

        sanitized_new: list[dict] = []
        for raw in generated_by_role[role]:
            if not isinstance(raw, dict):
                raise ValueError("本地模型返回的音符格式无效。")
            try:
                tick = _note_int(raw, "tick")
                pitch = _note_int(raw, "pitch")
                duration = _note_int(raw, "duration")
                velocity = _note_int(raw, "velocity")
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("本地模型返回的音符缺少或包含无效字段。") from exc

            if tick < range_start or tick >= effective_end:
                continue
            pitch = max(0, min(127, pitch))
            velocity = max(1, min(127, velocity))
            clamped_duration = max(1, min(duration, effective_end - tick))
            sanitized_new.append({
                "pitch": pitch,
                "tick": tick,
                "duration": clamped_duration,
                "velocity": velocity,
            })

        if is_vocal:
            sanitized_new = normalize_ai_vocal_notes(
                sanitized_new,
                bar_ticks=eff_bar_ticks,
                length_ticks=length_ticks,
                ppq=ppq,
                min_tick=range_start,
                max_end_tick=effective_end,
            )

        next_idx = 1
        for item in sanitized_new:
            note_id = f"{role}-infill-{next_idx}"
            while note_id in existing_ids:
                next_idx += 1
                note_id = f"{role}-infill-{next_idx}"
            existing_ids.add(note_id)
            next_idx += 1

            kept_notes.append(
                {
                    "id": note_id,
                    "pitch": item["pitch"],
                    "tick": item["tick"],
                    "duration": item["duration"],
                    "velocity": item["velocity"],
                }
            )

        kept_notes.sort(key=lambda item: (item["tick"], item["pitch"]))
        if is_vocal:
            kept_notes = enforce_vocal_monophony(kept_notes)
        if len(kept_notes) > MAX_NOTES_PER_TRACK:
            raise ValueError(f"轨道 {role} 音符数超过上限 {MAX_NOTES_PER_TRACK}。")
        track["notes"] = kept_notes

    return merged


def _timeout_value(value: object) -> float:
    invalid = f"推理超时时间必须是 {int(MIN_LOCAL_MIDI_TIMEOUT)}–{int(MAX_LOCAL_MIDI_TIMEOUT)} 秒之间的数字。"
    if isinstance(value, bool):
        raise ValueError(invalid)
    try:
        timeout = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(invalid) from None
    if not isfinite(timeout) or not MIN_LOCAL_MIDI_TIMEOUT <= timeout <= MAX_LOCAL_MIDI_TIMEOUT:
        raise ValueError(invalid)
    return timeout


def _bool_field(config: dict, key: str, default: bool, label: str) -> bool:
    value = config.get(key, default)
    if type(value) is not bool:
        raise ValueError(f"{label}必须是布尔值。")
    return value


def _track_instrument_spec(track: dict) -> tuple[int, bool]:
    eff = track.get("instrument") or track["role"]
    if eff == "vocal":
        return 73, False
    spec = INSTRUMENTS.get(eff)
    if spec is None:
        raise LocalMidiValidationError(f"不支持的轨道乐器：{eff}")
    is_drum = spec[2] is None
    return (0 if is_drum else int(spec[2])), is_drum


def _error_detail(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    if isinstance(body, dict):
        detail = body.get("error") or body.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
    return None


def _extract_returned_by_role(data: dict, target_tracks: list[str]) -> dict[str, list[dict]]:
    raw_tracks = data.get("tracks")
    if not isinstance(raw_tracks, list):
        raise LocalMidiBadGatewayError("本地 MIDI-GPT 缺少 tracks 返回数据。")
    returned_by_role = {
        item.get("role"): item.get("notes")
        for item in raw_tracks
        if isinstance(item, dict) and isinstance(item.get("role"), str)
    }
    generated_by_role: dict[str, list[dict]] = {}
    for role in target_tracks:
        notes = returned_by_role.get(role)
        if not isinstance(notes, list):
            raise LocalMidiBadGatewayError(f"本地 MIDI-GPT 缺少目标轨道 {role} 的返回音符。")
        generated_by_role[role] = notes
    return generated_by_role


def fallback_arrange_section(
    plan: dict,
    score: dict,
    first_bar: int,
    last_bar: int,
    target_tracks: list[str],
    *,
    style: str | None = None,
    bar_degrees: list[int] | tuple[int, ...] | None = None,
) -> dict:
    """Rule-based fallback replacing notes in [first_bar, last_bar] on target_tracks."""
    ppq = int(score.get("ppq", PPQ))
    bar_ticks = int(plan["meter"][0]) * ppq * 4 // int(plan["meter"][1])
    range_start = first_bar * bar_ticks
    range_end = (last_bar + 1) * bar_ticks

    tracks_by_role = {track["role"]: track for track in score.get("tracks", [])}
    eff_by_role: dict[str, str] = {}
    for role in target_tracks:
        track = tracks_by_role.get(role)
        eff = (track.get("instrument") or role) if track else role
        eff_by_role[role] = "melody" if eff == "vocal" else eff

    unique_eff_roles = tuple(dict.fromkeys(eff_by_role.values()))
    if not unique_eff_roles:
        return copy.deepcopy(score)

    arranged = arrange(
        MusicPlan(
            plan["tempo"],
            plan["key"],
            plan["mode"],
            tuple(plan["meter"]),
            plan["bars"],
            style or plan["style"],
            unique_eff_roles,
            (),
        ),
        bar_degrees=bar_degrees,
    )
    notes_by_eff = {
        part.role: [
            {
                "pitch": note.pitch,
                "tick": note.tick,
                "duration": note.duration,
                "velocity": note.velocity,
            }
            for note in part.notes
            if range_start <= note.tick < range_end
        ]
        for part in arranged.tracks
    }
    generated_by_role = {role: notes_by_eff.get(eff, []) for role, eff in eff_by_role.items()}
    return merge_infilled_score(score, generated_by_role, range_start, range_end, bar_ticks=bar_ticks)


def fallback_arrange_tracks(
    plan: dict,
    score: dict,
    missing_roles: list[str],
    *,
    bar_degrees: list[int] | tuple[int, ...] | None = None,
) -> dict:
    """Rule-based fallback generating notes for newly added tracks."""
    if not missing_roles:
        return copy.deepcopy(score)
    return fallback_arrange_section(plan, score, 0, int(plan["bars"]) - 1, missing_roles, bar_degrees=bar_degrees)


def fallback_arrange_extend(plan: dict, score: dict, old_bars: int, new_bars: int) -> dict:
    """Rule-based fallback continuing active non-vocal tracks for bars [old_bars, new_bars)."""
    active_roles = [
        track["role"]
        for track in score.get("tracks", [])
        if not track.get("muted", False) and (track.get("instrument") or track["role"]) != "vocal"
    ]
    if not active_roles or old_bars >= new_bars:
        return copy.deepcopy(score)
    return fallback_arrange_section(plan, score, old_bars, new_bars - 1, active_roles)


@dataclass(frozen=True)
class LocalMidiClient:
    enabled: bool = True
    base_url: str = DEFAULT_LOCAL_MIDI_URL
    timeout: float = DEFAULT_LOCAL_MIDI_TIMEOUT
    use_for_generate: bool = True
    fallback_to_arrange: bool = True

    @classmethod
    def default(cls) -> "LocalMidiClient":
        return cls()

    @classmethod
    def from_config(cls, config: object) -> "LocalMidiClient":
        if not isinstance(config, dict):
            raise ValueError("本地 MIDI-GPT 配置必须是 JSON 对象。")
        enabled = _bool_field(config, "enabled", True, "启用开关")
        base_url = validate_local_midi_url(config.get("base_url", DEFAULT_LOCAL_MIDI_URL))
        timeout = _timeout_value(config.get("timeout", DEFAULT_LOCAL_MIDI_TIMEOUT))
        use_for_generate = _bool_field(config, "use_for_generate", True, "首次生成开关")
        fallback_to_arrange = _bool_field(config, "fallback_to_arrange", True, "回退开关")
        return cls(
            enabled=enabled,
            base_url=base_url,
            timeout=timeout,
            use_for_generate=use_for_generate,
            fallback_to_arrange=fallback_to_arrange,
        )

    def config(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "base_url": self.base_url,
            "timeout": self.timeout,
            "use_for_generate": self.use_for_generate,
            "fallback_to_arrange": self.fallback_to_arrange,
        }

    def _request(
        self,
        method: str,
        path: str,
        *,
        payload: dict | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        read_timeout = self.timeout if timeout is None else timeout
        timeout_cfg = httpx.Timeout(read_timeout, connect=min(1.5, read_timeout))
        try:
            response = httpx.request(
                method,
                f"{self.base_url}{path}",
                json=payload,
                timeout=timeout_cfg,
                follow_redirects=False,
                trust_env=False,
            )
            response.raise_for_status()
        except httpx.TimeoutException:
            raise LocalMidiTimeoutError("本地 MIDI-GPT 请求超时。") from None
        except httpx.HTTPStatusError as error:
            detail = _error_detail(error.response)
            code = error.response.status_code
            if code == 422:
                raise LocalMidiValidationError(detail or "本地 MIDI-GPT 参数或拍号校验失败。") from None
            if code == 429:
                raise LocalMidiBusyError(detail or "本地 MIDI-GPT 正在执行推理任务，请稍候重试。") from None
            if code == 503:
                raise LocalMidiUnavailableError(detail or "本地 MIDI-GPT 服务暂不可用。") from None
            if code == 504:
                raise LocalMidiTimeoutError(detail or "本地 MIDI-GPT 推理超时。") from None
            raise LocalMidiBadGatewayError(detail or f"本地 MIDI-GPT 返回 HTTP {code}。") from None
        except (httpx.RequestError, UnicodeError):
            raise LocalMidiUnavailableError("无法连接本地 MIDI-GPT 推理服务。") from None

        try:
            data = response.json()
        except ValueError:
            raise LocalMidiBadGatewayError("本地 MIDI-GPT 返回了无效的 JSON 响应。") from None
        if not isinstance(data, dict):
            raise LocalMidiBadGatewayError("本地 MIDI-GPT 返回格式无效。")
        return data

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/health", timeout=min(2.0, self.timeout))

    def unload(self) -> dict[str, Any]:
        return self._request("POST", "/unload", payload={}, timeout=min(10.0, self.timeout))

    def generate_score(self, plan: MusicPlan, *, options: dict | None = None) -> MusicScore:
        if not self.enabled:
            raise LocalMidiDisabledError("请先在设置中启用本地 MIDI-GPT 引擎。")
        tracks_payload = []
        for role in plan.tracks:
            if role != "vocal" and role not in INSTRUMENTS:
                raise LocalMidiValidationError(f"不支持的音轨角色：{role}")
            program, is_drum = _track_instrument_spec({"role": role})
            tracks_payload.append(
                {
                    "role": role,
                    "program": program,
                    "is_drum": is_drum,
                    "is_vocal": role == "vocal",
                }
            )
        plan_payload = {
            "tempo": plan.tempo,
            "key": plan.key,
            "mode": plan.mode,
            "meter": list(plan.meter),
            "bars": plan.bars,
            "style": plan.style,
            "tracks": list(plan.tracks),
        }
        data = self._request(
            "POST",
            "/generate",
            payload={"plan": plan_payload, "tracks": tracks_payload, "options": options or {}},
        )
        raw_tracks = data.get("tracks")
        if not isinstance(raw_tracks, list):
            raise LocalMidiBadGatewayError("本地 MIDI-GPT 缺少 tracks 返回数据。")
        notes_by_role = {
            item.get("role"): item.get("notes")
            for item in raw_tracks
            if isinstance(item, dict) and isinstance(item.get("role"), str)
        }
        bar_ticks = plan.meter[0] * PPQ * 4 // plan.meter[1]
        length_ticks = plan.bars * bar_ticks
        tracks: list[Track] = []
        for role in plan.tracks:
            raw_notes = notes_by_role.get(role)
            if not isinstance(raw_notes, list):
                raise LocalMidiBadGatewayError(f"本地 MIDI-GPT 缺少轨道 {role} 的音符数据。")
            sanitized: list[dict] = []
            for raw in raw_notes:
                if not isinstance(raw, dict):
                    raise LocalMidiBadGatewayError("本地 MIDI-GPT 返回了无效音符对象。")
                try:
                    tick = _note_int(raw, "tick")
                    pitch = _note_int(raw, "pitch")
                    duration = _note_int(raw, "duration")
                    velocity = _note_int(raw, "velocity")
                except (KeyError, TypeError, ValueError) as exc:
                    raise LocalMidiBadGatewayError("本地 MIDI-GPT 返回的音符缺少或包含无效字段。") from exc
                if not 0 <= tick < length_ticks:
                    continue
                sanitized.append(
                    {
                        "pitch": max(0, min(127, pitch)),
                        "tick": tick,
                        "duration": max(1, min(duration, length_ticks - tick)),
                        "velocity": max(1, min(127, velocity)),
                    }
                )
            if len(sanitized) > MAX_NOTES_PER_TRACK:
                raise LocalMidiValidationError(f"轨道 {role} 音符数超过上限 {MAX_NOTES_PER_TRACK}。")
            sanitized.sort(key=lambda item: (item["tick"], item["pitch"]))
            if role == "vocal":
                sanitized = normalize_ai_vocal_notes(
                    sanitized,
                    bar_ticks=bar_ticks,
                    length_ticks=length_ticks,
                    ppq=PPQ,
                )
            notes = [
                Note(f"{role}-{idx}", item["pitch"], item["tick"], item["duration"], item["velocity"])
                for idx, item in enumerate(sanitized, 1)
            ]
            track_name = "人声" if role == "vocal" else INSTRUMENTS[role][0]
            tracks.append(Track(role, track_name, notes, instrument="vocal" if role == "vocal" else None))
        return MusicScore(PPQ, length_ticks, tracks)

    def _build_compose_tracks(
        self,
        score: dict,
        target_tracks: list[str],
        *,
        allow_vocal_overwrite: bool = False,
        condition_on_vocal: bool = False,
    ) -> list[dict[str, Any]]:
        tracks_by_role = {track["role"]: track for track in score.get("tracks", [])}
        for role in target_tracks:
            track = tracks_by_role.get(role)
            if track is None:
                raise LocalMidiValidationError(f"找不到重绘目标轨道：{role}")
            if track.get("muted", False):
                raise LocalMidiValidationError("静音轨道不能作为重绘目标，请先取消静音。")
            if (track.get("instrument") or track["role"]) == "vocal" and not allow_vocal_overwrite:
                raise LocalMidiValidationError(
                    "人声轨道包含歌词与调音参数，默认禁止重绘；如需覆盖请勾选确认清空该段人声调音。"
                )

        target_set = set(target_tracks)
        tracks_payload = []
        for track in score["tracks"]:
            role = track["role"]
            is_target = role in target_set
            eff = track.get("instrument") or role
            is_muted = bool(track.get("muted", False))
            ignore = (not is_target) and (is_muted or (eff == "vocal" and not condition_on_vocal))
            program, is_drum = _track_instrument_spec(track)
            notes_payload = (
                []
                if ignore
                else [
                    {
                        "pitch": int(note["pitch"]),
                        "tick": int(note["tick"]),
                        "duration": int(note["duration"]),
                        "velocity": int(note["velocity"]),
                    }
                    for note in track["notes"]
                ]
            )
            tracks_payload.append(
                {
                    "role": role,
                    "program": program,
                    "is_drum": is_drum,
                    "is_vocal": eff == "vocal",
                    "target": is_target,
                    "ignore": ignore,
                    "notes": notes_payload,
                }
            )
        return tracks_payload

    def compose_section(
        self,
        plan: dict,
        score: dict,
        *,
        first_bar: int,
        last_bar: int,
        target_tracks: list[str],
        allow_vocal_overwrite: bool = False,
        style: str | None = None,
        options: dict | None = None,
        condition_on_vocal: bool = False,
    ) -> tuple[dict, str]:
        if not self.enabled:
            raise LocalMidiDisabledError("请先在设置中启用本地 MIDI-GPT 引擎。")
        if score.get("ppq") != PPQ:
            raise LocalMidiValidationError(f"局部重绘仅支持 {PPQ} PPQ 乐谱。")
        bars = int(plan["bars"])
        if not (0 <= first_bar <= last_bar < bars):
            raise LocalMidiValidationError("重绘小节范围超出乐谱长度。")
        if (
            not isinstance(target_tracks, list)
            or not target_tracks
            or any(not isinstance(role, str) or not role for role in target_tracks)
            or len(set(target_tracks)) != len(target_tracks)
        ):
            raise LocalMidiValidationError("请至少选择一条有效的重绘目标轨道。")

        tracks_payload = self._build_compose_tracks(
            score,
            target_tracks,
            allow_vocal_overwrite=allow_vocal_overwrite,
            condition_on_vocal=condition_on_vocal,
        )
        mode = "track_ar" if (first_bar == 0 and last_bar == bars - 1) else "infill"
        endpoint = "/infill" if mode == "infill" else "/compose"
        plan_payload = {
            "tempo": plan["tempo"],
            "key": plan["key"],
            "mode": plan["mode"],
            "meter": list(plan["meter"]),
            "bars": bars,
            "style": style or plan["style"],
        }
        target_bars = list(range(first_bar, last_bar + 1))
        data = self._request(
            "POST",
            endpoint,
            payload={
                "mode": mode,
                "plan": plan_payload,
                "tracks": tracks_payload,
                "target_bars": target_bars,
                "options": options or {},
            },
        )
        generated_by_role = _extract_returned_by_role(data, target_tracks)
        bar_ticks = int(plan["meter"][0]) * PPQ * 4 // int(plan["meter"][1])
        range_start = first_bar * bar_ticks
        range_end = (last_bar + 1) * bar_ticks
        try:
            merged = merge_infilled_score(score, generated_by_role, range_start, range_end, bar_ticks=bar_ticks)
        except ValueError as exc:
            raise LocalMidiValidationError(str(exc)) from None
        return merged, mode

    def generate_tracks(
        self,
        plan: dict,
        score: dict,
        new_roles: list[str],
        *,
        options: dict | None = None,
        allow_vocal_overwrite: bool = False,
        condition_on_vocal: bool = False,
    ) -> dict:
        if not new_roles:
            return copy.deepcopy(score)
        merged, _ = self.compose_section(
            plan,
            score,
            first_bar=0,
            last_bar=int(plan["bars"]) - 1,
            target_tracks=new_roles,
            allow_vocal_overwrite=allow_vocal_overwrite,
            options=options,
            condition_on_vocal=condition_on_vocal,
        )
        return merged

    def extend_bars(
        self,
        plan: dict,
        score: dict,
        old_bars: int,
        new_bars: int,
        *,
        options: dict | None = None,
    ) -> dict:
        if not self.enabled:
            raise LocalMidiDisabledError("请先在设置中启用本地 MIDI-GPT 引擎。")
        if score.get("ppq") != PPQ:
            raise LocalMidiValidationError(f"续写仅支持 {PPQ} PPQ 乐谱。")
        if not (1 <= old_bars < new_bars):
            raise LocalMidiValidationError("续写小节范围无效。")
        active_roles = [
            track["role"]
            for track in score.get("tracks", [])
            if not track.get("muted", False) and (track.get("instrument") or track["role"]) != "vocal"
        ]
        if not active_roles:
            return copy.deepcopy(score)

        tracks_payload = self._build_compose_tracks(score, active_roles)
        plan_payload = {
            "tempo": plan["tempo"],
            "key": plan["key"],
            "mode": plan["mode"],
            "meter": list(plan["meter"]),
            "bars": new_bars,
            "style": plan["style"],
        }
        target_bars = list(range(old_bars, new_bars))
        data = self._request(
            "POST",
            "/compose",
            payload={
                "mode": "extend_ar",
                "old_bars": old_bars,
                "plan": plan_payload,
                "tracks": tracks_payload,
                "target_bars": target_bars,
                "options": options or {},
            },
        )
        generated_by_role = _extract_returned_by_role(data, active_roles)
        bar_ticks = int(plan["meter"][0]) * PPQ * 4 // int(plan["meter"][1])
        range_start = old_bars * bar_ticks
        range_end = new_bars * bar_ticks
        try:
            return merge_infilled_score(score, generated_by_role, range_start, range_end, bar_ticks=bar_ticks)
        except ValueError as exc:
            raise LocalMidiValidationError(str(exc)) from None

    def infill_score(
        self,
        plan: dict,
        score: dict,
        *,
        timeline_range: dict,
        target_tracks: list[str],
        allow_vocal_overwrite: bool = False,
        options: dict | None = None,
    ) -> tuple[dict, tuple[int, int]]:
        if not self.enabled:
            raise LocalMidiDisabledError("请先在设置中启用本地 MIDI-GPT 引擎。")
        if score.get("ppq") != PPQ:
            raise LocalMidiValidationError(f"局部重绘仅支持 {PPQ} PPQ 乐谱。")
        if not isinstance(timeline_range, dict):
            raise LocalMidiValidationError("时间选区数据无效。")
        try:
            first_bar, last_bar, _ = bars_for_timeline_range(
                plan,
                timeline_range.get("start_tick"),
                timeline_range.get("end_tick"),
                score["ppq"],
            )
        except (ValueError, TypeError, KeyError) as exc:
            raise LocalMidiValidationError(str(exc)) from None

        merged, _ = self.compose_section(
            plan,
            score,
            first_bar=first_bar,
            last_bar=last_bar,
            target_tracks=target_tracks,
            allow_vocal_overwrite=allow_vocal_overwrite,
            options=options,
        )
        return merged, (first_bar + 1, last_bar + 1)


def parse_bool_env(name: str, default: bool) -> bool:
    """Parse a boolean environment flag, falling back to default when unset or invalid."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    return default


class MidiWorkerManager:
    """Manage the optional co-launched local MIDI-GPT sidecar subprocess."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        base_url: str = DEFAULT_LOCAL_MIDI_URL,
        model: str = "prism_medium",
        device: str = "auto",
        idle_unload_seconds: float = 300.0,
        python_path: Path | None = None,
        script_path: Path | None = None,
    ) -> None:
        self.enabled = enabled
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.device = device
        self.idle_unload_seconds = idle_unload_seconds

        repo_root = Path(__file__).resolve().parents[2]
        if python_path is None:
            env_py = os.getenv("MUSICCRAFT_MIDI_WORKER_PYTHON", "").strip()
            python_path = Path(env_py).expanduser() if env_py else (repo_root / ".midigpt-venv" / "bin" / "python")
        if script_path is None:
            script_path = repo_root / "services" / "midi_worker" / "server.py"

        self.python_path = python_path
        self.script_path = script_path

        parsed = urlsplit(self.base_url)
        raw_host = parsed.hostname or "127.0.0.1"
        self.host = "127.0.0.1" if raw_host == "::1" else raw_host
        self.port = parsed.port or 8010
        self._process: subprocess.Popen | None = None
        self.status = "disabled"

    def _check_health(self) -> bool:
        try:
            response = httpx.get(
                f"{self.base_url}/health",
                timeout=0.6,
                follow_redirects=False,
                trust_env=False,
            )
            return response.status_code == 200
        except (httpx.RequestError, UnicodeError):
            return False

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
            "--model",
            self.model,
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

    def __enter__(self) -> "MidiWorkerManager":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.stop()
