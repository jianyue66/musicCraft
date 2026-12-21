"""Route musical creation to local MIDI-GPT first, falling back only on unavailability."""

from __future__ import annotations

from dataclasses import asdict

from .local_midi import (
    LocalMidiBadGatewayError,
    LocalMidiBusyError,
    LocalMidiClient,
    LocalMidiDisabledError,
    LocalMidiError,
    LocalMidiTimeoutError,
    LocalMidiUnavailableError,
    LocalMidiValidationError,
    fallback_arrange_extend,
    fallback_arrange_section,
    fallback_arrange_tracks,
)
from .midi import arrange
from .planner import MusicPlan

FALLBACK_ERRORS = (
    LocalMidiDisabledError,
    LocalMidiUnavailableError,
    LocalMidiTimeoutError,
    LocalMidiBadGatewayError,
)


def local_midi_status(error: LocalMidiError) -> int:
    if isinstance(error, (LocalMidiDisabledError, LocalMidiUnavailableError)):
        return 503
    if isinstance(error, LocalMidiTimeoutError):
        return 504
    if isinstance(error, LocalMidiBusyError):
        return 429
    if isinstance(error, LocalMidiValidationError):
        return 422
    return 502


def _can_fallback_on_error(error: LocalMidiError, *, allow_unsupported_meter: bool = False) -> bool:
    if isinstance(error, FALLBACK_ERRORS):
        return True
    if allow_unsupported_meter and isinstance(error, LocalMidiValidationError):
        detail = str(error).lower()
        return "拍号" in str(error) or "meter" in detail
    return False


class ScoreComposer:
    """Orchestrates local MIDI-GPT calls and controlled rule-based fallback."""

    def __init__(self, client: LocalMidiClient) -> None:
        self.client = client
        self.used_midi_gpt = False
        self.used_fallback = False
        self.fallback_warnings: list[str] = []
        self.actions: list[str] = []

    def _local_active(self) -> bool:
        return self.client.enabled and self.client.use_for_generate

    def generate(
        self,
        plan_obj: MusicPlan,
        seed_melody: list[dict] | None = None,
        options: dict | None = None,
    ) -> dict:
        if self._local_active():
            try:
                score = self.client.generate_score(plan_obj, options=options)
                self.used_midi_gpt = True
                self.actions.append("本地 MIDI-GPT 演奏")
                return asdict(score)
            except LocalMidiError as error:
                if not self.client.fallback_to_arrange or not _can_fallback_on_error(error, allow_unsupported_meter=True):
                    raise
                self.used_fallback = True
                self.fallback_warnings.append(f"本地 MIDI-GPT 未能生成（{error}），已回退至内置规则编曲。")
                self.actions.append("已回退规则编曲")
                return asdict(arrange(plan_obj, seed_melody))
        self.used_fallback = True
        self.actions.append("规则编曲（本地引擎未启用）")
        return asdict(arrange(plan_obj, seed_melody))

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
        bar_degrees: list[int] | tuple[int, ...] | None = None,
    ) -> dict:
        bar_text = f"第 {first_bar + 1} 小节" if first_bar == last_bar else f"第 {first_bar + 1}–{last_bar + 1} 小节"
        if self._local_active():
            try:
                merged, _ = self.client.compose_section(
                    plan,
                    score,
                    first_bar=first_bar,
                    last_bar=last_bar,
                    target_tracks=target_tracks,
                    allow_vocal_overwrite=allow_vocal_overwrite,
                    style=style,
                    options=options,
                    condition_on_vocal=condition_on_vocal,
                )
                self.used_midi_gpt = True
                self.actions.append(f"本地 MIDI-GPT 重编{bar_text}")
                return merged
            except LocalMidiError as error:
                if not self.client.fallback_to_arrange or not _can_fallback_on_error(error):
                    raise
                self.used_fallback = True
                self.fallback_warnings.append(f"本地 MIDI-GPT 重编{bar_text}失败（{error}），已回退至内置规则编曲。")
                self.actions.append(f"已回退规则编曲{bar_text}")
                return fallback_arrange_section(
                    plan, score, first_bar, last_bar, target_tracks, style=style, bar_degrees=bar_degrees
                )
        self.used_fallback = True
        self.actions.append(f"规则重编{bar_text}（本地引擎未启用）")
        return fallback_arrange_section(
            plan, score, first_bar, last_bar, target_tracks, style=style, bar_degrees=bar_degrees
        )

    def generate_tracks(
        self,
        plan: dict,
        score: dict,
        missing_roles: list[str],
        *,
        allow_vocal_overwrite: bool = False,
        condition_on_vocal: bool = False,
        bar_degrees: list[int] | tuple[int, ...] | None = None,
    ) -> dict:
        if self._local_active():
            try:
                merged = self.client.generate_tracks(
                    plan,
                    score,
                    missing_roles,
                    allow_vocal_overwrite=allow_vocal_overwrite,
                    condition_on_vocal=condition_on_vocal,
                )
                self.used_midi_gpt = True
                self.actions.append("本地 MIDI-GPT 新增音轨")
                tracks_by_role = {t.get("role"): t for t in merged.get("tracks", [])}
                empty_roles = [role for role in missing_roles if not tracks_by_role.get(role, {}).get("notes")]
                if empty_roles:
                    merged = fallback_arrange_tracks(plan, merged, empty_roles, bar_degrees=bar_degrees)
                    self.used_fallback = True
                    self.fallback_warnings.append(
                        f"本地 MIDI-GPT 未为新增轨道（{', '.join(empty_roles)}）生成音符，已自动补全声部。"
                    )
                return merged
            except LocalMidiError as error:
                if not self.client.fallback_to_arrange or not _can_fallback_on_error(error):
                    raise
                self.used_fallback = True
                self.fallback_warnings.append(f"本地 MIDI-GPT 新增音轨失败（{error}），已回退至内置规则编曲。")
                self.actions.append("已回退规则生成音轨")
                return fallback_arrange_tracks(plan, score, missing_roles, bar_degrees=bar_degrees)
        self.used_fallback = True
        self.actions.append("规则生成音轨（本地引擎未启用）")
        return fallback_arrange_tracks(plan, score, missing_roles, bar_degrees=bar_degrees)

    def extend_bars(self, plan: dict, score: dict, old_bars: int, new_bars: int) -> dict:
        bar_text = f"第 {old_bars + 1}–{new_bars} 小节"
        if self._local_active():
            try:
                merged = self.client.extend_bars(plan, score, old_bars, new_bars)
                self.used_midi_gpt = True
                self.actions.append(f"本地 MIDI-GPT 续写{bar_text}")
                return merged
            except LocalMidiError as error:
                if not self.client.fallback_to_arrange or not _can_fallback_on_error(error):
                    raise
                self.used_fallback = True
                self.fallback_warnings.append(f"本地 MIDI-GPT 续写{bar_text}失败（{error}），已回退至内置规则编曲。")
                self.actions.append(f"已回退规则续写{bar_text}")
                return fallback_arrange_extend(plan, score, old_bars, new_bars)
        self.used_fallback = True
        self.actions.append(f"规则续写{bar_text}（本地引擎未启用）")
        return fallback_arrange_extend(plan, score, old_bars, new_bars)

    def metadata(self, operations: list[dict], *, custom_summary: str | None = None) -> dict[str, str]:
        has_det = any(op.get("type") not in ("compose_section", "update_plan") for op in operations) or any(
            op.get("type") == "update_plan" and set(op.get("changes", {})) - {"bars", "tracks"}
            for op in operations
        )
        if self.used_midi_gpt and (has_det or self.used_fallback):
            engine = "hybrid"
        elif self.used_midi_gpt:
            engine = "midi_gpt"
        elif self.used_fallback and has_det:
            engine = "hybrid"
        elif self.used_fallback:
            engine = "rule_fallback"
        else:
            engine = "deterministic"

        if custom_summary and custom_summary.strip():
            return {"engine": engine, "summary": custom_summary.strip()}

        op_labels = {
            "add_track": "新增轨道",
            "remove_track": "删除轨道",
            "clear_track": "清空轨道",
            "rename_track": "重命名轨道",
            "reorder_tracks": "调整轨道顺序",
            "set_track_mute": "调整轨道静音",
            "solo_tracks": "独奏轨道",
            "clone_track": "克隆轨道",
            "set_voice_config": "切换人声配置",
            "fill_lyrics": "智能填词",
            "harmonize_vocal": "生成人声和声",
            "fit_vocal_range": "适配人声音域",
            "shape_vocal_expression": "塑形人声表情",
            "draw_pitch_envelope": "绘制人声音高包络",
            "compose_vocal_from_lyrics": "词生曲生成人声轨",
            "arrange_for_vocal": "围绕人声生成编曲",
        }
        parts = list(dict.fromkeys(self.actions))
        det_labels = list(dict.fromkeys(
            op_labels[op.get("type")]
            for op in operations
            if op.get("type") in op_labels
        ))
        if det_labels:
            parts.extend(det_labels)
        elif has_det and parts:
            parts.append("精确乐谱编辑")
        summary = " + ".join(parts) if parts else "精确乐谱编辑"
        return {"engine": engine, "summary": summary}
