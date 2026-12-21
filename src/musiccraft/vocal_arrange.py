"""Vocal-conditioned multi-track arrangement driven by user style prompts and harmony inference."""

from __future__ import annotations

import copy
import math
from typing import Any

from .composer import ScoreComposer
from .instruments import INSTRUMENT_CATALOG, INSTRUMENT_MAP, grouped_role_prompt_map
from .local_midi import VALID_DENSITY_LEVELS
from .midi import PITCHED_CHANNELS, PPQ, PROGRESSIONS, SCALES
from .planner import PITCHES, STYLES, TRACK_ROLES
from .remote_planner import RemotePlanner, RemotePlannerError, RemotePlannerTimeout

NOTE_NAMES = ("C", "Db", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B")
SHARP_NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")

_ROLE_POLYPHONY_CAP: dict[str, int] = {
    "bass": 1,
    "low_bowed": 1,
    "lead": 1,
    "lead_high": 1,
    "arpeggio": 2,
    "chord_comp": 3,
    "pad": 2,
    "drums": 2,
}

_ROLE_KEEP_PRIORITY: dict[str, int] = {
    "bass": 0,
    "chord_comp": 1,
    "pad": 2,
    "arpeggio": 3,
    "low_bowed": 4,
    "lead": 5,
    "lead_high": 6,
}

_ROLE_MIX_DEFAULTS: dict[str, tuple[int, int]] = {
    "bass": (82, 0),
    "drums": (72, 0),
    "chord_comp": (70, -24),
    "arpeggio": (68, 26),
    "pad": (60, 22),
    "low_bowed": (66, -20),
    "lead": (60, 30),
    "lead_high": (58, -30),
}

_STYLE_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("jazz", ("爵士", "jazz", "bossa", "swing", "摇摆", "蓝调", "blues")),
    ("rock", ("摇滚", "rock", "港风", "乐队", "朋克", "punk", "重金属", "金属", "band")),
    ("lofi", ("lofi", "lo-fi", "复古", "chill", "慵懒", "咖啡", "深夜", "磁带")),
    ("ambient", ("氛围", "ambient", "空灵", "冥想", "轻音乐", "治愈", "寂静", "梦幻")),
    ("cinematic", ("电影", "交响", "管弦", "古风", "国风", "史诗", "配乐", "cinematic", "orchestral", "仙侠")),
)

_MANUAL_ALIASES: tuple[tuple[str, str], ...] = (
    ("民谣吉他", "steel_guitar"),
    ("木吉他", "steel_guitar"),
    ("钢弦吉他", "steel_guitar"),
    ("尼龙吉他", "nylon_guitar"),
    ("古典吉他", "nylon_guitar"),
    ("电吉他", "clean_guitar"),
    ("吉他", "nylon_guitar"),
    ("电钢琴", "electric_piano"),
    ("电钢", "electric_piano"),
    ("钢琴", "piano"),
    ("木贝斯", "acoustic_bass"),
    ("合成贝斯", "synth_bass"),
    ("贝斯", "bass"),
    ("轻鼓", "drums"),
    ("架子鼓", "drums"),
    ("鼓组", "drums"),
    ("鼓点", "drums"),
    ("沙锤", "drums"),
    ("鼓", "drums"),
    ("小提琴", "violin"),
    ("大提琴", "cello"),
    ("中提琴", "viola"),
    ("弦乐", "melody"),
    ("长笛", "flute"),
    ("笛子", "flute"),
    ("竹笛", "flute"),
    ("古筝", "guzheng"),
    ("琵琶", "pipa"),
    ("二胡", "erhu"),
    ("萨克斯", "alto_sax"),
    ("口琴", "harmonica"),
    ("合成器", "pad"),
    ("铺底", "pad"),
    ("pad", "pad"),
)


def _is_vocal_track(track: dict) -> bool:
    return (track.get("instrument") or track.get("role")) == "vocal"


def _chord_symbol(root_pc: int, triad_pcs: tuple[int, int, int], *, use_sharps: bool) -> str:
    names = SHARP_NOTE_NAMES if use_sharps else NOTE_NAMES
    name = names[root_pc % 12]
    third = (triad_pcs[1] - root_pc) % 12
    fifth = (triad_pcs[2] - root_pc) % 12
    if third == 3 and fifth == 6:
        return f"{name}dim"
    if third == 3:
        return f"{name}m"
    return name


def infer_vocal_chords(plan: dict, vocal_notes: list[dict], *, ppq: int = PPQ) -> dict[str, Any]:
    """Infer diatonic per-bar chord degrees and vocal density labels from vocal melody notes."""
    meter = tuple(plan.get("meter", [4, 4]))
    bars = max(1, int(plan.get("bars", 8)))
    bar_ticks = meter[0] * ppq * 4 // meter[1]
    beat_ticks = max(1, bar_ticks // (2 if meter == (6, 8) else meter[0]))
    key = str(plan.get("key", "C"))
    mode = str(plan.get("mode", "major"))
    style = str(plan.get("style", "pop"))
    root_pc = (PITCHES[key[0]] + {"#": 1, "b": -1, "": 0}[key[1:]]) % 12
    use_sharps = "#" in key or key in ("G", "D", "A", "E", "B")
    scale = SCALES[mode]
    progression = PROGRESSIONS.get(style, PROGRESSIONS["pop"])
    candidate_degrees = (0, 1, 2, 3, 4, 5) if mode == "major" else (0, 2, 3, 4, 5, 6)

    triads: dict[int, tuple[int, int, int]] = {}
    for deg in range(7):
        triads[deg] = (
            (root_pc + scale[deg % 7]) % 12,
            (root_pc + scale[(deg + 2) % 7]) % 12,
            (root_pc + scale[(deg + 4) % 7]) % 12,
        )

    degrees: list[int] = []
    chords: list[dict[str, Any]] = []

    for bar in range(bars):
        start = bar * bar_ticks
        end = start + bar_ticks
        pc_weights: dict[int, float] = {}
        note_count = 0
        for note in vocal_notes:
            n_start = int(note["tick"])
            n_end = n_start + int(note["duration"])
            overlap = min(end, n_end) - max(start, n_start)
            if overlap <= 0:
                continue
            note_count += 1
            pc = int(note["pitch"]) % 12
            rel = max(0, n_start - start)
            strong_beat = 1.5 if (rel % beat_ticks < ppq // 4 and (rel // beat_ticks) in (0, 2)) else 1.0
            pc_weights[pc] = pc_weights.get(pc, 0.0) + (overlap / ppq) * strong_beat

        if note_count == 0:
            density = "rest"
        elif note_count <= 2:
            density = "sparse"
        elif note_count <= 5:
            density = "medium"
        else:
            density = "dense"

        if not pc_weights:
            chosen_deg = 0 if bar == bars - 1 else progression[bar % len(progression)]
        else:
            best_deg = 0
            best_score = -1e9
            for deg in candidate_degrees:
                t_root, t_third, t_fifth = triads[deg]
                t_seventh = (root_pc + scale[(deg + 6) % 7]) % 12
                score = 0.0
                for pc, w in pc_weights.items():
                    if pc == t_root:
                        score += 3.0 * w
                    elif pc == t_third:
                        score += 2.5 * w
                    elif pc == t_fifth:
                        score += 2.0 * w
                    elif pc == t_seventh:
                        score += 0.5 * w
                    elif any((pc - member) % 12 in (1, 11) for member in (t_root, t_third, t_fifth)):
                        score -= 1.5 * w
                if bar in (0, bars - 1) and deg == 0:
                    score += 0.8
                if len(degrees) >= 2 and degrees[-1] == deg and degrees[-2] == deg:
                    score -= 2.2
                elif len(degrees) >= 1 and degrees[-1] == deg:
                    score -= 0.4
                if score > best_score:
                    best_score = score
                    best_deg = deg
            chosen_deg = best_deg

        degrees.append(chosen_deg)
        chords.append({
            "bar": bar + 1,
            "degree": chosen_deg,
            "symbol": _chord_symbol(triads[chosen_deg][0], triads[chosen_deg], use_sharps=use_sharps),
            "density": density,
        })

    return {"degrees": degrees, "chords": chords}


def _sanitize_instrument_list(raw_tracks: object, *, max_tracks: int) -> list[str]:
    if not isinstance(raw_tracks, list):
        return []
    cleaned: list[str] = []
    has_drums = False
    for item in raw_tracks:
        if not isinstance(item, str):
            continue
        inst = item.strip()
        if inst not in INSTRUMENT_MAP or inst == "vocal" or inst in cleaned:
            continue
        if inst == "drums":
            if has_drums:
                continue
            has_drums = True
        elif sum(1 for x in cleaned if x != "drums") >= max_tracks:
            continue
        cleaned.append(inst)
    return cleaned


def _parse_arrangement_prompt_local(prompt: str, *, max_tracks: int) -> dict[str, Any]:
    lowered = prompt.lower()
    style = "pop"
    for candidate_style, keywords in _STYLE_KEYWORDS:
        if any(kw in lowered for kw in keywords):
            style = candidate_style
            break

    matched: list[tuple[int, str]] = []
    occupied_spans: list[tuple[int, int]] = []

    def _claim(term: str, inst_id: str) -> None:
        idx = lowered.find(term)
        if idx < 0:
            return
        span = (idx, idx + len(term))
        if any(not (span[1] <= a or span[0] >= b) for a, b in occupied_spans):
            return
        occupied_spans.append(span)
        if inst_id == "clean_guitar" and style == "rock" and "电吉他" in term:
            inst_id = "overdrive_guitar"
        if all(existing != inst_id for _, existing in matched):
            matched.append((idx, inst_id))

    for term, inst_id in _MANUAL_ALIASES:
        _claim(term, inst_id)

    for spec in sorted(INSTRUMENT_CATALOG, key=lambda s: len(s.zh_name), reverse=True):
        if spec.is_vocal:
            continue
        _claim(spec.zh_name.lower(), spec.id)
        if len(spec.en_name) >= 4:
            _claim(spec.en_name.lower(), spec.id)

    matched.sort(key=lambda pair: pair[0])
    tracks = _sanitize_instrument_list([inst_id for _, inst_id in matched], max_tracks=max_tracks)

    if not tracks:
        if any(kw in lowered for kw in ("民谣", "弹唱", "清淡", "木质", "原声")):
            tracks = ["steel_guitar", "bass", "piano"]
        elif any(kw in lowered for kw in ("古风", "国风", "仙侠", "武侠")):
            tracks = ["guzheng", "cello", "flute"]
        elif any(kw in lowered for kw in ("电子", "edm", "synth", "赛博")):
            tracks = ["pad", "electric_piano", "synth_bass", "drums"]
        elif style == "rock":
            tracks = ["clean_guitar", "bass", "drums"]
        elif style == "jazz":
            tracks = ["electric_piano", "acoustic_bass", "drums"]
        elif style == "lofi":
            tracks = ["electric_piano", "bass", "drums"]
        elif style == "ambient":
            tracks = ["piano", "pad", "cello"]
        elif style == "cinematic":
            tracks = ["piano", "cello", "pad"]
        else:
            tracks = ["piano", "bass", "drums"]
        tracks = _sanitize_instrument_list(tracks, max_tracks=max_tracks)

    if any(kw in lowered for kw in ("饱满", "强烈", "密集", "高潮", "厚重", "热闹", "燃", "摇滚", "rock")):
        density = "medium"
    else:
        density = "low"

    track_density = _build_vocal_track_density(tracks, density)
    names = "、".join(INSTRUMENT_MAP[t].zh_name for t in tracks)
    return {
        "style": style,
        "tracks": tracks,
        "density": density,
        "track_density": track_density,
        "explanation": f"按提示词本地解析为 {style} 风格，配置 {names}（克制伴奏密度：{density}）。",
        "planner_mode": "local",
    }


def _build_vocal_track_density(tracks: list[str], base_density: str) -> dict[str, str]:
    """Keep vocal accompaniment sparse and clear by capping per-track density."""
    td: dict[str, str] = {}
    for inst in tracks:
        role = INSTRUMENT_MAP[inst].arrange_role
        if role in ("bass", "pad", "low_bowed", "lead", "lead_high"):
            td[inst] = "low"
        elif role == "drums":
            td[inst] = "medium" if base_density == "medium" else "low"
        else:
            td[inst] = "low" if base_density == "low" else "medium"
    return td


def plan_arrangement_from_prompt(
    prompt: str,
    *,
    plan: dict,
    vocal_notes: list[dict],
    lyrics_draft: dict | None = None,
    tracks_override: list[str] | None = None,
    planner: RemotePlanner | None = None,
    max_accompaniment_tracks: int = 8,
) -> dict[str, Any]:
    """Resolve arrangement style, instrument ensemble, and density from a user prompt."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("请输入编曲风格提示词。")
    clean_prompt = prompt.strip()
    if len(clean_prompt) > 500:
        raise ValueError("编曲提示词不能超过 500 字。")

    cap = max(1, min(14, int(max_accompaniment_tracks)))
    override_clean = _sanitize_instrument_list(tracks_override, max_tracks=cap) if tracks_override else []
    if tracks_override and not override_clean:
        raise ValueError("手动指定的乐器列表不包含有效的非人声乐器。")

    pitches = [int(n["pitch"]) for n in vocal_notes] if vocal_notes else []
    vocal_summary = (
        f"共 {len(vocal_notes)} 个音符，音域 MIDI {min(pitches)}–{max(pitches)}"
        if pitches else "无人声音符"
    )
    lyrics_hint = ""
    if isinstance(lyrics_draft, dict) and str(lyrics_draft.get("raw_text") or "").strip():
        lyrics_hint = f"\n词稿参考（前 300 字）：{str(lyrics_draft['raw_text']).strip()[:300]}"

    result: dict[str, Any] | None = None
    if planner is not None and getattr(planner, "api_key", ""):
        sys_msg = (
            "你是专业音乐编曲总监。当前任务是为已有的主唱人声编写伴奏，核心原则是「克制、留白、突出人声」："
            "优先选择 2–4 条功能互补的伴奏轨（如 1 条和声乐器 + 1 条贝斯 + 可选 1 条轻鼓或柔和铺底），"
            "避免堆砌多条高密度主奏乐器与人声抢频段；默认整体密度用 low，仅在用户明确要求热烈/摇滚时用 medium。"
            "只能从给定的非人声乐器 ID 中挑选（禁止包含 vocal），最多 1 个 drums。只输出合法 JSON 对象。"
        )
        user_msg = (
            f"用户编曲要求：{clean_prompt}\n"
            f"当前工程：{plan.get('tempo', 90)} BPM，{plan.get('key', 'C')} {plan.get('mode', 'major')}，"
            f"{plan.get('meter', [4, 4])}，{plan.get('bars', 8)} 小节。\n"
            f"人声概况：{vocal_summary}{lyrics_hint}\n"
            f"可选风格 style：{list(STYLES)}\n"
            f"可选乐器 ID（按分类）：{grouped_role_prompt_map()}\n"
            f"请输出 2 到 {min(4, cap)} 条精炼互补的伴奏轨（不含 vocal），返回 JSON：\n"
            '{"style":"pop","tracks":["piano","bass","drums"],"density":"low","track_density":{"bass":"low","drums":"low"},"explanation":"简短中文编制说明"}'
        )
        try:
            data = planner.chat_json([
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": user_msg},
            ])
            chosen_style = data.get("style") if data.get("style") in STYLES else plan.get("style", "pop")
            chosen_tracks = _sanitize_instrument_list(data.get("tracks"), max_tracks=min(4, cap))
            raw_density = data.get("density")
            # Keep vocal accompaniment restrained: downgrade "high" to "medium" to avoid clutter.
            if raw_density == "high":
                chosen_density = "medium"
            elif raw_density in VALID_DENSITY_LEVELS and raw_density != "auto":
                chosen_density = raw_density
            else:
                chosen_density = "low"
            td = _build_vocal_track_density(chosen_tracks, chosen_density)
            raw_td = data.get("track_density")
            if isinstance(raw_td, dict):
                for k, v in raw_td.items():
                    if k in chosen_tracks and v in ("low", "medium"):
                        td[k] = v
            explanation = str(data.get("explanation") or "").strip()[:240]
            if chosen_tracks:
                result = {
                    "style": chosen_style,
                    "tracks": chosen_tracks,
                    "density": chosen_density,
                    "track_density": td,
                    "explanation": explanation or f"AI 按提示词规划了 {chosen_style} 风格伴奏编制。",
                    "planner_mode": "ai",
                }
        except (RemotePlannerTimeout, RemotePlannerError):
            result = None

    if result is None:
        result = _parse_arrangement_prompt_local(clean_prompt, max_tracks=cap)

    if override_clean:
        result["tracks"] = override_clean
        result["track_density"] = {k: v for k, v in result.get("track_density", {}).items() if k in override_clean}
        names = "、".join(INSTRUMENT_MAP[t].zh_name for t in override_clean)
        result["explanation"] = f"{result['explanation']}（已按手动指定调整为：{names}）"
    return result


def arrange_from_vocal(
    plan: dict,
    score: dict,
    *,
    prompt: str,
    vocal_track_role: str | None = None,
    tracks_override: list[str] | None = None,
    replace_existing_accompaniment: bool = True,
    lyrics_draft: dict | None = None,
    planner: RemotePlanner | None = None,
    composer: ScoreComposer | None = None,
) -> dict[str, Any]:
    """Generate accompaniment around existing vocal tracks while keeping all vocal tracks strictly untouched."""
    from .editing import validate_plan, validate_score

    if not isinstance(plan, dict) or not isinstance(score, dict) or not isinstance(score.get("tracks"), list):
        raise ValueError("当前工程缺少有效乐谱，无法围绕人声编曲。")

    work_plan = copy.deepcopy(plan)
    work_score = copy.deepcopy(score)
    vocal_tracks = [t for t in work_score["tracks"] if _is_vocal_track(t)]
    if not vocal_tracks:
        raise ValueError("当前工程没有人声轨道，请先生成或创建人声轨。")

    vocal_snapshots = {t["role"]: copy.deepcopy(t) for t in vocal_tracks}

    if vocal_track_role:
        primary_vocal = next((t for t in vocal_tracks if t["role"] == vocal_track_role), None)
        if primary_vocal is None:
            raise ValueError(f"找不到指定的人声轨道：{vocal_track_role}")
    else:
        primary_vocal = next((t for t in vocal_tracks if not t.get("muted", False) and t.get("notes")), None)
        if primary_vocal is None:
            primary_vocal = next((t for t in vocal_tracks if t.get("notes")), None)

    if primary_vocal is None or not primary_vocal.get("notes"):
        raise ValueError("人声轨道为空，请先通过词生曲或编辑器录入人声旋律。")

    ppq = int(work_score.get("ppq", PPQ))
    meter = tuple(work_plan["meter"])
    bar_ticks = meter[0] * ppq * 4 // meter[1]
    max_vocal_end = max(int(n["tick"]) + int(n["duration"]) for t in vocal_tracks for n in t.get("notes", []))
    needed_bars = max(1, math.ceil(max_vocal_end / bar_ticks))
    aligned_bars = min(32, max(int(work_plan.get("bars", 8)), ((needed_bars + 3) // 4) * 4))
    work_plan["bars"] = aligned_bars
    work_score["length_ticks"] = aligned_bars * bar_ticks

    kept_tracks = (
        [t for t in work_score["tracks"] if _is_vocal_track(t)]
        if replace_existing_accompaniment
        else list(work_score["tracks"])
    )
    kept_pitched = sum(1 for t in kept_tracks if (t.get("instrument") or t.get("role")) != "drums")
    kept_has_drums = any((t.get("instrument") or t.get("role")) == "drums" for t in kept_tracks)
    max_new_pitched = max(1, len(PITCHED_CHANNELS) - kept_pitched)

    arr_plan = plan_arrangement_from_prompt(
        prompt,
        plan=work_plan,
        vocal_notes=primary_vocal["notes"],
        lyrics_draft=lyrics_draft,
        tracks_override=tracks_override,
        planner=planner,
        max_accompaniment_tracks=max_new_pitched,
    )
    chosen_style = arr_plan["style"]
    target_instruments = [
        inst for inst in arr_plan["tracks"]
        if not (inst == "drums" and kept_has_drums)
    ]
    if not target_instruments:
        target_instruments = ["piano"]

    work_plan["style"] = chosen_style
    chord_info = infer_vocal_chords(work_plan, primary_vocal["notes"], ppq=ppq)

    used_roles = {t["role"] for t in kept_tracks}
    new_tracks: list[dict] = []
    target_roles: list[str] = []
    role_by_inst: dict[str, str] = {}
    inst_by_role: dict[str, str] = {}
    pan_flip = 1
    for inst in target_instruments:
        if inst in TRACK_ROLES and inst not in used_roles:
            role = inst
        else:
            idx = 1
            while f"track-{idx}" in used_roles:
                idx += 1
            role = f"track-{idx}"
        used_roles.add(role)
        target_roles.append(role)
        role_by_inst[inst] = role
        inst_by_role[role] = inst
        arrange_role = INSTRUMENT_MAP[inst].arrange_role
        default_vol, default_pan = _ROLE_MIX_DEFAULTS.get(arrange_role, (70, 0))
        pan = default_pan * pan_flip if default_pan != 0 else 0
        if default_pan != 0:
            pan_flip *= -1
        new_tracks.append({
            "role": role,
            "name": INSTRUMENT_MAP[inst].zh_name,
            "notes": [],
            "instrument": None if role == inst else inst,
            "muted": False,
            "volume": default_vol,
            "pan": pan,
        })

    work_score["tracks"] = kept_tracks + new_tracks
    work_plan["tracks"] = [t["role"] for t in work_score["tracks"]]

    gen_options: dict[str, Any] = {
        "density": arr_plan.get("density", "low"),
        "temperature": 0.85,
    }
    mapped_td = {
        role_by_inst[inst]: lvl
        for inst, lvl in (arr_plan.get("track_density") or {}).items()
        if inst in role_by_inst
    }
    if mapped_td:
        gen_options["track_density"] = mapped_td

    warnings: list[str] = []
    fallback_roles: list[str] = []
    if composer is not None:
        composed_score = composer.compose_section(
            work_plan,
            work_score,
            first_bar=0,
            last_bar=work_plan["bars"] - 1,
            target_tracks=target_roles,
            allow_vocal_overwrite=False,
            style=chosen_style,
            options=gen_options,
            condition_on_vocal=True,
            bar_degrees=chord_info["degrees"],
        )
        warnings.extend(composer.fallback_warnings)
        tracks_by_role = {t["role"]: t for t in composed_score.get("tracks", [])}
        empty_roles = [r for r in target_roles if not tracks_by_role.get(r, {}).get("notes")]
        if composer.used_midi_gpt:
            if not empty_roles:
                engine = "midi_gpt"
            elif len(empty_roles) < len(target_roles):
                engine = "hybrid"
                fallback_roles = empty_roles
                names = "、".join(INSTRUMENT_MAP[inst_by_role[r]].zh_name for r in empty_roles)
                warnings.append(f"本地 MIDI-GPT 未为部分轨道生成音符，已自动补全伴奏：{names}。")
            else:
                engine = "rule_fallback"
                fallback_roles = list(target_roles)
                warnings.append("本地 MIDI-GPT 未生成有效伴奏音符，已自动回退至和声感知伴奏。")
        else:
            engine = "rule_fallback"
            fallback_roles = list(target_roles)
    else:
        composed_score = copy.deepcopy(work_score)
        engine = "rule_fallback"
        fallback_roles = list(target_roles)

    if fallback_roles:
        composed_score = _build_vocal_supportive_fallback(
            work_plan,
            composed_score,
            fallback_roles,
            inst_by_role,
            chord_info,
            primary_vocal["notes"],
            ppq=ppq,
        )

    pitched_target_count = sum(1 for r in target_roles if INSTRUMENT_MAP[inst_by_role[r]].arrange_role != "drums")
    composed_score = polish_accompaniment_for_vocal(
        composed_score,
        target_roles,
        primary_vocal["notes"],
        ppq=ppq,
        max_voices_with_vocal=max(4, min(6, pitched_target_count)),
        max_voices_rest=max(5, min(7, pitched_target_count + 1)),
    )

    # Safety net: guarantee no newly arranged accompaniment track is left empty after polishing.
    polished_by_role = {t["role"]: t for t in composed_score.get("tracks", [])}
    still_empty = [r for r in target_roles if not polished_by_role.get(r, {}).get("notes")]
    if still_empty:
        backfilled = _build_vocal_supportive_fallback(
            work_plan,
            composed_score,
            still_empty,
            inst_by_role,
            chord_info,
            primary_vocal["notes"],
            ppq=ppq,
        )
        composed_score = polish_accompaniment_for_vocal(
            backfilled,
            still_empty,
            primary_vocal["notes"],
            ppq=ppq,
            max_voices_with_vocal=max(4, len(still_empty) * 2),
            max_voices_rest=max(5, len(still_empty) * 2),
        )

    # Strictly restore every vocal track from its read-only snapshot.
    composed_score["tracks"] = [
        copy.deepcopy(vocal_snapshots[t["role"]]) if t["role"] in vocal_snapshots else t
        for t in composed_score["tracks"]
    ]
    work_plan["tracks"] = [t["role"] for t in composed_score["tracks"]]
    if warnings:
        existing_warnings = list(work_plan.get("warnings") or [])
        for w in warnings:
            if w not in existing_warnings:
                existing_warnings.append(w)
        work_plan["warnings"] = existing_warnings

    validate_plan(work_plan, editable=True)
    validate_score(work_plan, composed_score)
    return {
        "plan": work_plan,
        "score": composed_score,
        "chords": chord_info["chords"],
        "style": chosen_style,
        "tracks": target_roles,
        "explanation": arr_plan["explanation"],
        "planner_mode": arr_plan["planner_mode"],
        "engine": engine,
        "warnings": warnings,
    }


def _fit_pitch_in_bounds(pitch: int, low: int, high: int) -> int:
    while pitch < low and pitch + 12 <= 127:
        pitch += 12
    while pitch > high and pitch - 12 >= 0:
        pitch -= 12
    return max(0, min(127, pitch))


def _vocal_intervals(vocal_notes: list[dict]) -> list[tuple[int, int, int]]:
    return sorted(
        (int(n["tick"]), int(n["tick"]) + int(n["duration"]), int(n["pitch"]))
        for n in vocal_notes
    )


def _active_vocal_pitches(intervals: list[tuple[int, int, int]], start: int, end: int) -> list[int]:
    out: list[int] = []
    for vs, ve, vp in intervals:
        if vs >= end:
            break
        if ve > start:
            out.append(vp)
    return out


def _vocal_active_at(intervals: list[tuple[int, int, int]], tick: int) -> bool:
    for vs, ve, _ in intervals:
        if vs > tick:
            break
        if vs <= tick < ve:
            return True
    return False


def _build_vocal_supportive_fallback(
    plan: dict,
    score: dict,
    target_roles: list[str],
    inst_by_role: dict[str, str],
    chord_info: dict[str, Any],
    vocal_notes: list[dict],
    *,
    ppq: int = PPQ,
) -> dict:
    """Generate calm, spacious, vocal-supportive accompaniment when MIDI-GPT is offline."""
    out = copy.deepcopy(score)
    meter = tuple(plan["meter"])
    bars = int(plan["bars"])
    bar_ticks = meter[0] * ppq * 4 // meter[1]
    pulse_count = 2 if meter == (6, 8) else meter[0]
    pulse = bar_ticks // pulse_count
    eighth = max(1, ppq // 2)
    length_ticks = bars * bar_ticks
    key = str(plan["key"])
    mode = str(plan["mode"])
    style = str(plan.get("style", "pop"))
    root = PITCHES[key[0]] + {"#": 1, "b": -1, "": 0}[key[1:]]
    scale = SCALES[mode]
    degrees = chord_info["degrees"]
    chords_meta = chord_info["chords"]
    v_intervals = _vocal_intervals(vocal_notes)
    vocal_floor = min((vp for _, _, vp in v_intervals), default=60)
    ceiling = max(48, vocal_floor - 3)

    tracks_by_role = {t["role"]: t for t in out["tracks"]}
    for role in target_roles:
        track = tracks_by_role.get(role)
        if track is None:
            continue
        inst = inst_by_role.get(role) or track.get("instrument") or role
        spec = INSTRUMENT_MAP[inst]
        ar = spec.arrange_role
        low, high = spec.pitch_range
        harm_high = min(high, ceiling) if ceiling >= low + 7 else high
        notes: list[dict] = []

        for bar in range(bars):
            start = bar * bar_ticks
            deg = degrees[bar] if bar < len(degrees) else 0
            density = chords_meta[bar]["density"] if bar < len(chords_meta) else "medium"
            triad = [root + scale[(deg + i) % 7] + 12 * ((deg + i) // 7) for i in (0, 2, 4)]

            if ar == "bass":
                p_root = _fit_pitch_in_bounds(36 + triad[0], low, min(high, 55))
                p_fifth = _fit_pitch_in_bounds(36 + triad[2], low, min(high, 55))
                half = bar_ticks // 2
                notes.append({"pitch": p_root, "tick": start, "duration": max(eighth, half - 40), "velocity": 74})
                if pulse_count >= 3 and density != "rest":
                    notes.append({"pitch": p_fifth, "tick": start + half, "duration": max(eighth, bar_ticks - half - 40), "velocity": 64})
            elif ar == "chord_comp":
                voicing = [_fit_pitch_in_bounds(48 + p, low, harm_high) for p in triad[:3]]
                voicing = sorted(set(voicing))
                if style in ("ambient", "cinematic") or density == "dense":
                    for p in voicing:
                        notes.append({"pitch": p, "tick": start, "duration": bar_ticks - 40, "velocity": 56})
                else:
                    half = bar_ticks // 2
                    for p in voicing:
                        notes.append({"pitch": p, "tick": start, "duration": max(eighth, half - 40), "velocity": 62})
                    # Gentle light chord touch on beat 3 (2 notes only for breathing room)
                    for p in voicing[:2]:
                        notes.append({"pitch": p, "tick": start + half, "duration": max(eighth, bar_ticks - half - 50), "velocity": 52})
            elif ar == "pad":
                voicing = sorted({_fit_pitch_in_bounds(48 + p, low, harm_high) for p in (triad[0], triad[2])})
                for p in voicing:
                    notes.append({"pitch": p, "tick": start, "duration": bar_ticks - 30, "velocity": 48})
            elif ar == "low_bowed":
                p_root = _fit_pitch_in_bounds(48 + triad[0], low, min(high, 60))
                notes.append({"pitch": p_root, "tick": start, "duration": bar_ticks - 40, "velocity": 54})
            elif ar == "arpeggio":
                voicing = [_fit_pitch_in_bounds(48 + p, low, harm_high) for p in triad]
                step_ticks = pulse if density == "dense" else max(eighth, pulse // 2)
                steps = bar_ticks // step_ticks
                pattern = (0, 2, 1, 2)
                for s in range(steps):
                    t = start + s * step_ticks
                    if density == "dense" and s % 2 == 1:
                        continue
                    p = voicing[pattern[s % len(pattern)]]
                    notes.append({"pitch": p, "tick": t, "duration": max(eighth, step_ticks - 30), "velocity": 58 if s == 0 else 48})
            elif ar == "drums":
                if style == "ambient":
                    notes.append({"pitch": 36, "tick": start, "duration": 90, "velocity": 58})
                else:
                    for beat in range(pulse_count):
                        t = start + beat * pulse
                        if beat == 0:
                            notes.append({"pitch": 36, "tick": t, "duration": 90, "velocity": 72})
                        elif beat == 2 and pulse_count >= 4:
                            notes.append({"pitch": 36, "tick": t, "duration": 90, "velocity": 62})
                        elif beat % 2 == 1:
                            notes.append({"pitch": 38, "tick": t, "duration": 90, "velocity": 60})
                        notes.append({"pitch": 42, "tick": t, "duration": 60, "velocity": 42})
            else:
                # Lead / counter-melody instruments: prefer vocal rests or open beats in each bar.
                if not _active_vocal_pitches(v_intervals, start, start + bar_ticks):
                    p1 = _fit_pitch_in_bounds(60 + triad[0], low, high)
                    p2 = _fit_pitch_in_bounds(60 + triad[2], low, high)
                    notes.append({"pitch": p1, "tick": start, "duration": max(eighth, bar_ticks // 2 - 40), "velocity": 58})
                    notes.append({"pitch": p2, "tick": start + bar_ticks // 2, "duration": max(eighth, bar_ticks // 2 - 40), "velocity": 54})
                else:
                    for beat in range(pulse_count - 1, -1, -1):
                        b_start = start + beat * pulse
                        b_end = start + (beat + 1) * pulse
                        if not _active_vocal_pitches(v_intervals, b_start, b_end):
                            p_fill = _fit_pitch_in_bounds(60 + triad[2 if beat > 0 else 0], low, high)
                            notes.append({"pitch": p_fill, "tick": b_start, "duration": max(eighth, pulse - 40), "velocity": 52})
                            break

        if not notes:
            # If the vocal line spans every beat of every bar, provide sparse register-carved counter-notes.
            step_bars = 2 if bars >= 4 else 1
            for bar in range(0, bars, step_bars):
                start = bar * bar_ticks
                deg = degrees[bar] if bar < len(degrees) else 0
                triad = [root + scale[(deg + i) % 7] + 12 * ((deg + i) // 7) for i in (0, 2, 4)]
                p_anchor = _fit_pitch_in_bounds(48 + triad[2], low, harm_high)
                notes.append({
                    "pitch": p_anchor,
                    "tick": start,
                    "duration": max(eighth, bar_ticks - 40),
                    "velocity": 48,
                })

        track["notes"] = [
            {
                "id": f"{role}-{idx}",
                "pitch": n["pitch"],
                "tick": n["tick"],
                "duration": max(1, min(n["duration"], length_ticks - n["tick"])),
                "velocity": n["velocity"],
            }
            for idx, n in enumerate(notes, 1)
            if 0 <= n["tick"] < length_ticks
        ]
    return out


def _cap_track_polyphony(notes: list[dict], arrange_role: str, *, min_dur: int) -> list[dict]:
    """Enforce per-track simultaneous voice limits and remove duplicate-pitch collisions."""
    if not notes:
        return []
    cap = _ROLE_POLYPHONY_CAP.get(arrange_role, 2)
    ordered = sorted(notes, key=lambda n: (int(n["tick"]), int(n["pitch"]), -int(n["duration"])))

    # Group notes by exact onset tick.
    groups: list[tuple[int, list[dict]]] = []
    for n in ordered:
        t = int(n["tick"])
        if groups and groups[-1][0] == t:
            groups[-1][1].append(n)
        else:
            groups.append((t, [n]))

    drum_priority = {36: 0, 38: 1, 42: 2, 46: 3, 49: 4, 51: 5}
    active: list[dict] = []
    kept: list[dict] = []

    for tick, group in groups:
        active = [a for a in active if a["tick"] + a["duration"] > tick]
        # Deduplicate same pitch within onset group.
        dedup_map: dict[int, dict] = {}
        for item in group:
            p = int(item["pitch"])
            if p not in dedup_map or int(item["velocity"]) > int(dedup_map[p]["velocity"]):
                dedup_map[p] = dict(item)
        unique_group = list(dedup_map.values())

        if arrange_role == "drums":
            unique_group.sort(key=lambda n: (drum_priority.get(n["pitch"], 9), -n["velocity"]))
            chosen = unique_group[:cap]
            kept.extend(chosen)
            continue

        if arrange_role in ("bass", "low_bowed"):
            unique_group.sort(key=lambda n: (n["pitch"], -n["velocity"]))
            chosen = unique_group[:1]
        elif arrange_role in ("lead", "lead_high"):
            unique_group.sort(key=lambda n: (-n["pitch"], -n["velocity"]))
            chosen = unique_group[:1]
        else:
            unique_group.sort(key=lambda n: n["pitch"])
            if len(unique_group) <= cap:
                chosen = unique_group
            elif cap == 2:
                chosen = [unique_group[0], unique_group[-1]]
            else:
                chosen = [unique_group[0], unique_group[len(unique_group) // 2], unique_group[-1]]

        # Trim older sounding notes if adding this onset exceeds per-track cap.
        while active and len(active) + len(chosen) > cap:
            oldest = active.pop(0)
            new_dur = tick - oldest["tick"]
            if new_dur >= min_dur:
                oldest["duration"] = new_dur
            else:
                oldest["_drop"] = True

        # Also trim any active note sharing the exact same pitch.
        chosen_pitches = {c["pitch"] for c in chosen}
        still_active: list[dict] = []
        for a in active:
            if a["pitch"] in chosen_pitches:
                new_dur = tick - a["tick"]
                if new_dur >= min_dur:
                    a["duration"] = new_dur
                else:
                    a["_drop"] = True
            else:
                still_active.append(a)
        active = still_active

        for c in chosen:
            active.append(c)
            kept.append(c)

    return [n for n in kept if not n.get("_drop")]


def _carve_note_for_vocal(
    pitch: int,
    vel: int,
    ar: str,
    low: int,
    active_vp: list[int],
    *,
    is_vocal_at_onset: bool,
) -> tuple[int, int]:
    """Carve register below active vocal and duck velocity gently."""
    if ar == "drums":
        if is_vocal_at_onset:
            return pitch, max(32, min(68, round(vel * 0.78)))
        return pitch, max(36, min(80, round(vel * 0.90)))
    if active_vp:
        min_vp = min(active_vp)
        if ar in ("chord_comp", "pad", "arpeggio", "lead", "lead_high"):
            while pitch >= min_vp - 2 and pitch - 12 >= max(36, low):
                pitch -= 12
        vel_caps = {
            "bass": (40, 76),
            "chord_comp": (34, 64),
            "arpeggio": (34, 62),
            "pad": (30, 52),
            "low_bowed": (34, 56),
            "lead": (34, 52),
            "lead_high": (34, 50),
        }
        v_lo, v_hi = vel_caps.get(ar, (34, 62))
        return max(0, min(127, pitch)), max(v_lo, min(v_hi, round(vel * 0.78)))
    return max(0, min(127, pitch)), max(36, min(82, round(vel * 0.92)))


def _preserve_nonempty_pass1(
    raw_notes: list[dict],
    ar: str,
    low: int,
    v_intervals: list[tuple[int, int, int]],
    *,
    ppq: int,
    min_dur: int,
    length_ticks: int,
) -> list[dict]:
    """Recover sparse register-carved notes when Pass 1 yielding/chatter filters drop an entire track."""
    candidates: list[dict] = []
    for note in raw_notes:
        tick = int(note["tick"])
        if tick < 0 or tick >= length_ticks:
            continue
        dur = max(min_dur, min(int(note["duration"]), length_ticks - tick))
        active_vp = _active_vocal_pitches(v_intervals, tick, tick + dur)
        pitch, vel = _carve_note_for_vocal(
            int(note["pitch"]),
            int(note["velocity"]),
            ar,
            low,
            active_vp,
            is_vocal_at_onset=_vocal_active_at(v_intervals, tick),
        )
        candidates.append({"pitch": pitch, "tick": tick, "duration": dur, "velocity": vel})

    if ar in ("lead", "lead_high") and len(candidates) > 1:
        # Keep at most one quiet anchor note per bar so continuous vocals never erase a lead track.
        bar_span = max(1, ppq * 4)
        by_bar: dict[int, dict] = {}
        for item in sorted(candidates, key=lambda n: (n["tick"], n["pitch"])):
            by_bar.setdefault(item["tick"] // bar_span, item)
        return list(by_bar.values())
    return candidates


def _order_onset_voices(group: list[dict], arrange_role: str) -> list[dict]:
    """Order simultaneous notes within a single track so primary outer voices come first."""
    if len(group) <= 1:
        return list(group)
    if arrange_role in ("chord_comp", "pad", "arpeggio"):
        ordered = sorted(group, key=lambda n: (n["pitch"], -n["velocity"]))
        if len(ordered) >= 3:
            return [ordered[0], ordered[-1], *ordered[1:-1]]
        return ordered
    return sorted(group, key=lambda n: (-n["velocity"], n["pitch"]))


def polish_accompaniment_for_vocal(
    score: dict,
    target_roles: list[str],
    vocal_notes: list[dict],
    *,
    ppq: int = PPQ,
    max_voices_with_vocal: int = 4,
    max_voices_rest: int = 5,
) -> dict:
    """De-clutter accompaniment tracks: cap polyphony, carve vocal register, duck velocities, cap global voices."""
    out = copy.deepcopy(score)
    length_ticks = int(out["length_ticks"])
    min_dur = max(30, ppq // 8)
    v_intervals = _vocal_intervals(vocal_notes)
    target_set = set(target_roles)

    # Pass 1: Per-track vocal register carving, lead yielding, and per-track polyphony cap.
    role_meta: dict[str, str] = {}
    for track in out["tracks"]:
        role = track["role"]
        if role not in target_set:
            continue
        inst = track.get("instrument") or role
        spec = INSTRUMENT_MAP.get(inst)
        ar = spec.arrange_role if spec else "chord_comp"
        role_meta[role] = ar
        low, _ = spec.pitch_range if spec else (36, 84)
        raw_notes = track.get("notes", [])

        filtered: list[dict] = []
        for note in raw_notes:
            tick = int(note["tick"])
            dur = max(1, min(int(note["duration"]), length_ticks - tick))
            pitch = int(note["pitch"])
            vel = int(note["velocity"])
            if tick < 0 or tick >= length_ticks:
                continue

            if ar != "drums":
                active_vp = _active_vocal_pitches(v_intervals, tick, tick + dur)
                if active_vp:
                    # Drop micro-chatter notes during vocal singing.
                    if dur < ppq // 4:
                        continue
                    # Yield competing lead melodies while the singer is singing.
                    if ar in ("lead", "lead_high"):
                        continue
                pitch, vel = _carve_note_for_vocal(
                    pitch, vel, ar, low, active_vp, is_vocal_at_onset=_vocal_active_at(v_intervals, tick),
                )
            else:
                pitch, vel = _carve_note_for_vocal(
                    pitch, vel, ar, low, [], is_vocal_at_onset=_vocal_active_at(v_intervals, tick),
                )

            filtered.append({"pitch": pitch, "tick": tick, "duration": dur, "velocity": vel})

        if not filtered and raw_notes:
            filtered = _preserve_nonempty_pass1(
                raw_notes, ar, low, v_intervals, ppq=ppq, min_dur=min_dur, length_ticks=length_ticks,
            )

        track["notes"] = _cap_track_polyphony(filtered, ar, min_dur=min_dur)

    # Pass 2: Fair round-robin global simultaneous pitched voice budget across all target pitched tracks.
    events: list[tuple[int, int, int, str, dict]] = []
    for t_idx, track in enumerate(out["tracks"]):
        role = track["role"]
        if role not in target_set:
            continue
        ar = role_meta.get(role, "chord_comp")
        if ar == "drums":
            continue
        prio = _ROLE_KEEP_PRIORITY.get(ar, 4)
        for note in track["notes"]:
            events.append((note["tick"], prio, t_idx, role, note))

    events.sort(key=lambda item: (item[0], item[1], item[2], item[4]["pitch"]))
    active_global: list[list[Any]] = []  # [eff_rank, prio, role, note]

    idx = 0
    while idx < len(events):
        tick = events[idx][0]
        by_role: dict[str, tuple[int, int, list[dict]]] = {}
        while idx < len(events) and events[idx][0] == tick:
            _, prio, t_idx, role, note = events[idx]
            if role not in by_role:
                by_role[role] = (prio, t_idx, [])
            by_role[role][2].append(note)
            idx += 1

        active_global = [
            entry for entry in active_global
            if not entry[3].get("_gdrop") and entry[3]["tick"] + entry[3]["duration"] > tick
        ]
        active_by_role: dict[str, int] = {}
        for entry in active_global:
            active_by_role[entry[2]] = active_by_role.get(entry[2], 0) + 1

        queues: dict[str, tuple[int, int, list[dict]]] = {
            role: (prio, t_idx, _order_onset_voices(notes_at_tick, role_meta.get(role, "chord_comp")))
            for role, (prio, t_idx, notes_at_tick) in by_role.items()
        }
        budget = max_voices_with_vocal if _vocal_active_at(v_intervals, tick) else max_voices_rest

        while queues:
            role = min(queues, key=lambda r: (active_by_role.get(r, 0), queues[r][0], queues[r][1]))
            prio, t_idx, q = queues[role]
            note = q.pop(0)
            if not q:
                queues.pop(role)

            eff_rank = active_by_role.get(role, 0)
            pitch = note["pitch"]
            if any(a[3]["pitch"] == pitch and (a[0], a[1]) <= (eff_rank, prio) for a in active_global):
                note["_gdrop"] = True
                continue

            if len(active_global) >= budget:
                worst_idx = max(
                    range(len(active_global)),
                    key=lambda i: (active_global[i][0], active_global[i][1], -active_global[i][3]["tick"]),
                )
                worst_rank, worst_prio, worst_role, worst_note = active_global[worst_idx]
                if (worst_rank, worst_prio) > (eff_rank, prio):
                    active_global.pop(worst_idx)
                    active_by_role[worst_role] = max(0, active_by_role.get(worst_role, 1) - 1)
                    cut_dur = tick - worst_note["tick"]
                    if cut_dur >= min_dur:
                        worst_note["duration"] = cut_dur
                    else:
                        worst_note["_gdrop"] = True
                else:
                    note["_gdrop"] = True
                    continue

            active_global.append([eff_rank, prio, role, note])
            active_by_role[role] = eff_rank + 1

    # Pass 2 non-empty track guard: if a tight budget dropped all notes of a track, restore one primary note.
    for track in out["tracks"]:
        role = track["role"]
        if role not in target_set or role_meta.get(role) == "drums":
            continue
        t_notes = track.get("notes", [])
        if t_notes and all(n.get("_gdrop") for n in t_notes):
            t_notes[0].pop("_gdrop", None)

    for track in out["tracks"]:
        role = track["role"]
        if role not in target_set:
            continue
        cleaned = [
            {
                "id": f"{role}-{i}",
                "pitch": n["pitch"],
                "tick": n["tick"],
                "duration": max(1, min(n["duration"], length_ticks - n["tick"])),
                "velocity": n["velocity"],
            }
            for i, n in enumerate((n for n in track["notes"] if not n.get("_gdrop")), 1)
        ]
        cleaned.sort(key=lambda n: (n["tick"], n["pitch"]))
        track["notes"] = cleaned

    return out
