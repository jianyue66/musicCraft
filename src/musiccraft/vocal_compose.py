"""Compose singable monophonic vocal tracks directly from structured lyrics drafts."""

from __future__ import annotations

import copy
import math
import re
from typing import Any

from pypinyin import Style, pinyin as pypinyin_query

from .lyrics import parse_lyrics_draft_sections
from .midi import PITCHED_CHANNELS, PPQ, SCALES
from .planner import KEY_SIGNATURES, METERS, PITCHES, STYLES
from .remote_planner import RemotePlanner, RemotePlannerError, RemotePlannerTimeout
from .rhyme import HAN
from .vocal_compile import segment_vocal_phrases
from .voice import VOICE_ID, enforce_vocal_monophony, lyric_pinyin, normalize_ai_vocal_notes

VOCAL_RANGE_PRESETS: dict[str, tuple[int, int]] = {
    "female": (60, 79),   # C4 - G5
    "male": (48, 67),     # C3 - G4
    "soprano": (64, 84),  # E4 - C6
    "alto": (57, 76),     # A3 - E5
    "tenor": (52, 72),    # E3 - C5
    "bass": (43, 62),     # G2 - D4
    "auto": (60, 77),     # C4 - F5
}

MELODY_FEELS = ("lyrical", "narrative", "rhythmic")


def _token_tone(token: str) -> int:
    if not token or len(token) != 1 or not HAN.fullmatch(token):
        return 0
    raw = pypinyin_query(token, style=Style.TONE3, errors="ignore")
    if not raw or not raw[0]:
        return 0
    text = str(raw[0][0])
    if text and text[-1] in "1234":
        return int(text[-1])
    return 0


def _scale_pitches_in_range(key: str, mode: str, low: int, high: int) -> list[int]:
    root_pc = (PITCHES[key[0]] + {"#": 1, "b": -1, "": 0}[key[1:]]) % 12
    intervals = SCALES[mode]
    pcs = {(root_pc + step) % 12 for step in intervals}
    pitches = [p for p in range(max(0, low), min(127, high) + 1) if p % 12 in pcs]
    if not pitches:
        pitches = [max(0, min(127, (low + high) // 2))]
    return pitches


def _nearest_scale_index(scale_pitches: list[int], target: int) -> int:
    return min(range(len(scale_pitches)), key=lambda idx: (abs(scale_pitches[idx] - target), idx))


def plan_phrase_bars(
    sections: list[dict],
    *,
    meter: tuple[int, int] = (4, 4),
    ppq: int = PPQ,
    feel: str = "lyrical",
    max_bars: int = 32,
) -> tuple[list[dict], int]:
    """Allocate bar spans, tick bounds, and breath gaps for structured lyric phrases."""
    bar_ticks = meter[0] * ppq * 4 // meter[1]
    eighth = max(1, ppq // 2)
    phrases: list[dict] = []

    for section in sections:
        sec_label = section.get("label") or "主歌"
        sec_type = section.get("section_type") or "verse"
        for line in section.get("lines", []):
            tokens = [str(t).strip() for t in line.get("tokens", []) if str(t).strip()]
            while tokens and tokens[0] == "-":
                tokens.pop(0)
            if not tokens:
                continue
            n = len(tokens)
            min_bars = max(1, math.ceil((n + 1) * eighth / bar_ticks))
            if feel == "narrative":
                desired = max(min_bars, min(4, math.ceil((n + 1.0) / 6.5)))
            elif feel == "rhythmic":
                desired = max(min_bars, min(4, math.ceil((n + 0.5) / 7.5)))
            else:
                desired = max(min_bars, min(4, math.ceil((n + 1.5) / 5.0)))
            phrases.append({
                "id": f"phrase-{len(phrases) + 1}",
                "index": len(phrases),
                "section_label": sec_label,
                "section_type": sec_type,
                "text": str(line.get("text") or "".join(tokens)),
                "tokens": tokens,
                "tones": [_token_tone(tok) for tok in tokens],
                "min_bars": min_bars,
                "bars": desired,
            })

    if not phrases:
        raise ValueError("词稿为空，请先输入至少一句歌词。")

    if sum(p["min_bars"] for p in phrases) > max_bars:
        raise ValueError(f"歌词总长度超过 {max_bars} 小节上限，请精简词稿后再生成人声轨。")

    while sum(p["bars"] for p in phrases) > max_bars:
        shrinkable = [p for p in phrases if p["bars"] > p["min_bars"]]
        if not shrinkable:
            break
        victim = max(shrinkable, key=lambda p: (p["bars"] - p["min_bars"], p["bars"], -p["index"]))
        victim["bars"] -= 1

    cursor_bar = 0
    for idx, p in enumerate(phrases):
        span = p["bars"]
        start_tick = cursor_bar * bar_ticks
        end_tick = (cursor_bar + span) * bar_ticks
        preferred_gap = max(eighth, min(ppq, bar_ticks // 4))
        total_eighths = (end_tick - start_tick) // eighth
        min_needed = len(p["tokens"])
        max_gap_eighths = max(1, total_eighths - min_needed)
        gap_eighths = min(preferred_gap // eighth, max_gap_eighths)
        gap_ticks = max(eighth, gap_eighths * eighth)
        sing_end_tick = end_tick - gap_ticks
        if (sing_end_tick - start_tick) // eighth < min_needed:
            sing_end_tick = start_tick + min_needed * eighth

        p["start_bar"] = cursor_bar
        p["end_bar"] = cursor_bar + span - 1
        p["start_tick"] = start_tick
        p["end_tick"] = end_tick
        p["sing_end_tick"] = min(end_tick, sing_end_tick)
        p["is_section_end"] = (idx == len(phrases) - 1) or (phrases[idx + 1]["section_label"] != p["section_label"])
        p["is_song_end"] = idx == len(phrases) - 1
        cursor_bar += span

    total_bars = min(max_bars, max(4, ((cursor_bar + 3) // 4) * 4))
    return phrases, total_bars


def _allocate_phrase_rhythm(
    tokens: list[str],
    start_tick: int,
    sing_end_tick: int,
    *,
    ppq: int,
    bar_ticks: int,
    feel: str,
    variant_seed: int = 0,
) -> list[tuple[int, int]]:
    """Allocate exact len(tokens) eighth-grid (tick, duration) slots within [start_tick, sing_end_tick]."""
    n = len(tokens)
    if n == 0:
        return []
    eighth = max(1, ppq // 2)
    max_slots = max(1, bar_ticks // eighth)
    aligned_start = ((int(start_tick) + eighth - 1) // eighth) * eighth
    total_slots = max(n, (int(sing_end_tick) - aligned_start) // eighth)

    durs = [1] * n
    extra = total_slots - n

    if feel == "lyrical":
        cap_main = min(max_slots, 4)
        cap_end = min(max_slots, 6)
        cap_sustain = min(max_slots, 4)
    elif feel == "rhythmic":
        cap_main = min(max_slots, 2)
        cap_end = min(max_slots, 4)
        cap_sustain = min(max_slots, 3)
    else:
        cap_main = min(max_slots, 3)
        cap_end = min(max_slots, 5)
        cap_sustain = min(max_slots, 3)

    # First pass: stretch phrase-final token and explicit '-' sustains for singability.
    if extra > 0 and durs[-1] < cap_end:
        add_end = min(extra, cap_end - durs[-1], 2 if feel == "rhythmic" else 3)
        durs[-1] += add_end
        extra -= add_end

    for idx, tok in enumerate(tokens):
        if extra <= 0:
            break
        if tok == "-" and durs[idx] < cap_sustain:
            step = min(extra, cap_sustain - durs[idx])
            durs[idx] += step
            extra -= step

    # Second pass: give quarter-note breathing weight to alternating accented syllables.
    order = [i for i in range(n - 1) if (i + variant_seed) % 2 == 0] + [i for i in range(n - 1) if (i + variant_seed) % 2 == 1]
    for cap in (min(cap_main, 2), cap_main):
        for idx in order:
            if extra <= 0:
                break
            if durs[idx] < cap:
                durs[idx] += 1
                extra -= 1

    # Third pass: distribute remaining slots gracefully (favor end note, then earlier accents), clamped to 1 bar.
    while extra > 0:
        progressed = False
        if durs[-1] < max_slots:
            durs[-1] += 1
            extra -= 1
            progressed = True
            if extra <= 0:
                break
        for idx in order:
            if extra <= 0:
                break
            if durs[idx] < max_slots:
                durs[idx] += 1
                extra -= 1
                progressed = True
        if not progressed:
            break

    slots: list[tuple[int, int]] = []
    cursor = aligned_start
    for units in durs:
        dur = max(eighth, min(bar_ticks, units * eighth))
        slots.append((cursor, dur))
        cursor += dur
    return slots


def _compose_phrase_local(
    phrase: dict,
    *,
    scale_pitches: list[int],
    tonic_pc: int,
    ppq: int,
    bar_ticks: int,
    feel: str,
    is_section_end: bool,
    is_song_end: bool,
    variant_seed: int = 0,
    explicit_pinyins: list[str] | None = None,
) -> list[dict]:
    """Generate a tone-aware diatonic melody for one phrase."""
    tokens = phrase["tokens"]
    tones = phrase.get("tones") or [_token_tone(tok) for tok in tokens]
    n = len(tokens)
    if n == 0 or not scale_pitches:
        return []

    max_idx = len(scale_pitches) - 1
    sec_type = phrase.get("section_type", "verse")
    if sec_type == "chorus":
        lo_idx = int(max_idx * 0.45)
        hi_idx = max(lo_idx, int(max_idx * 0.95))
    elif sec_type == "prechorus":
        lo_idx = int(max_idx * 0.30)
        hi_idx = max(lo_idx, int(max_idx * 0.80))
    elif sec_type == "bridge":
        lo_idx = int(max_idx * 0.25)
        hi_idx = max(lo_idx, int(max_idx * 0.85))
    else:
        lo_idx = int(max_idx * 0.12)
        hi_idx = max(lo_idx, int(max_idx * 0.62))

    # Choose phrase starting degree smoothly near the section's comfort center.
    span = max(1, hi_idx - lo_idx)
    start_offsets = (0, 2, 1, 3, -1)
    idx_shift = start_offsets[(phrase.get("index", 0) + variant_seed) % len(start_offsets)]
    cur_idx = max(lo_idx, min(hi_idx, lo_idx + span // 2 + idx_shift))

    rhythm = _allocate_phrase_rhythm(
        tokens,
        phrase["start_tick"],
        phrase["sing_end_tick"],
        ppq=ppq,
        bar_ticks=bar_ticks,
        feel=feel,
        variant_seed=variant_seed,
    )

    notes: list[dict] = []
    for i, (tok, tone, (tick, dur)) in enumerate(zip(tokens, tones, rhythm)):
        if i == 0:
            step = 0
        elif tok == "-":
            step = 1 if ((i + variant_seed) % 2 == 0 and cur_idx < hi_idx) else (-1 if cur_idx > lo_idx else 0)
        elif tone == 1:
            step = 0 if cur_idx >= (lo_idx + hi_idx) // 2 else 1
        elif tone == 2:
            step = 2 if (i + variant_seed) % 3 == 0 else 1
        elif tone == 3:
            step = -2 if cur_idx - 2 >= lo_idx and (i + variant_seed) % 2 == 0 else -1
        elif tone == 4:
            step = -2 if cur_idx - 2 >= lo_idx and (i + variant_seed) % 3 == 0 else -1
        else:
            step = ((i + variant_seed) % 3) - 1

        # Encourage an expressive arch contour across the phrase.
        if i > 0 and i == n // 2 and sec_type in ("chorus", "prechorus") and cur_idx < hi_idx:
            step = max(step, 1)

        if i == n - 1:
            target_pcs = {tonic_pc} if (is_song_end or is_section_end) else {(tonic_pc + 7) % 12, (tonic_pc + 4) % 12, (tonic_pc + 2) % 12}
            candidates = [k for k in range(lo_idx, hi_idx + 1) if scale_pitches[k] % 12 in target_pcs]
            if not candidates:
                candidates = [k for k in range(len(scale_pitches)) if scale_pitches[k] % 12 in target_pcs]
            if candidates:
                cur_idx = min(candidates, key=lambda k: abs(k - cur_idx))
            else:
                cur_idx = max(lo_idx, min(hi_idx, cur_idx + step))
        else:
            cur_idx = max(lo_idx, min(hi_idx, cur_idx + step))

        explicit_py = explicit_pinyins[i] if (explicit_pinyins and i < len(explicit_pinyins)) else ""
        if tok == "-":
            vocal_data = {"lyric": "-"}
        else:
            vocal_data = {"lyric": tok, "pinyin": explicit_py if explicit_py else lyric_pinyin(tok)}

        velocity = 94 if i == 0 else (92 if i == n - 1 else (86 if sec_type == "chorus" else 80))
        notes.append({
            "pitch": scale_pitches[cur_idx],
            "tick": tick,
            "duration": dur,
            "velocity": velocity,
            "vocal": vocal_data,
        })

    return normalize_ai_vocal_notes(
        notes,
        bar_ticks=bar_ticks,
        length_ticks=phrase["end_tick"],
        ppq=ppq,
        min_tick=phrase["start_tick"],
        max_end_tick=phrase["end_tick"],
    )


def _bind_lyric_vocals(notes: list[dict], tokens: list[str], explicit_pinyins: list[str] | None = None) -> list[dict]:
    out: list[dict] = []
    for i, (note, tok) in enumerate(zip(notes, tokens)):
        explicit_py = explicit_pinyins[i] if (explicit_pinyins and i < len(explicit_pinyins)) else ""
        vocal_data = {"lyric": "-"} if tok == "-" else {"lyric": tok, "pinyin": explicit_py if explicit_py else lyric_pinyin(tok)}
        out.append({**note, "vocal": vocal_data})
    return out


def _align_ai_phrase_notes(
    raw_notes: list[dict],
    phrase: dict,
    *,
    scale_pitches: list[int],
    low: int,
    high: int,
    ppq: int,
    bar_ticks: int,
    feel: str,
    variant_seed: int = 0,
    explicit_pinyins: list[str] | None = None,
) -> list[dict] | None:
    """Validate/normalize AI-generated notes for one phrase while guaranteeing exact lyric preservation."""
    tokens = phrase["tokens"]
    n = len(tokens)
    if n == 0:
        return []

    parsed: list[dict] = []
    pitches_only: list[int] = []
    for item in raw_notes:
        if not isinstance(item, dict):
            continue
        raw_pitch = item.get("pitch")
        if type(raw_pitch) is not int:
            continue
        pitch = max(low, min(high, raw_pitch))
        pitches_only.append(pitch)
        raw_tick = item.get("tick")
        raw_dur = item.get("duration")
        raw_vel = item.get("velocity", 86)
        if type(raw_tick) is int and type(raw_dur) is int and raw_dur > 0:
            vel = raw_vel if (type(raw_vel) is int and 1 <= raw_vel <= 127) else 86
            parsed.append({
                "pitch": pitch,
                "tick": raw_tick,
                "duration": raw_dur,
                "velocity": vel,
            })

    if not pitches_only:
        return None

    # Exact count with valid timing: try honoring AI rhythm through strict normalization.
    if len(parsed) == n:
        normalized = normalize_ai_vocal_notes(
            parsed,
            bar_ticks=bar_ticks,
            length_ticks=phrase["end_tick"],
            ppq=ppq,
            min_tick=phrase["start_tick"],
            max_end_tick=phrase["end_tick"],
        )
        if len(normalized) == n:
            return _bind_lyric_vocals(normalized, tokens, explicit_pinyins)

    # Preserve AI pitch contour onto guaranteed legal monophonic rhythm slots.
    rhythm = _allocate_phrase_rhythm(
        tokens,
        phrase["start_tick"],
        phrase["sing_end_tick"],
        ppq=ppq,
        bar_ticks=bar_ticks,
        feel=feel,
        variant_seed=variant_seed,
    )
    rebuilt: list[dict] = []
    src_len = len(pitches_only)
    for i, (tick, dur) in enumerate(rhythm):
        src_idx = round(i * (src_len - 1) / (n - 1)) if n > 1 else 0
        raw_p = pitches_only[src_idx]
        snapped_p = scale_pitches[_nearest_scale_index(scale_pitches, raw_p)]
        rebuilt.append({
            "pitch": snapped_p,
            "tick": tick,
            "duration": dur,
            "velocity": 92 if i in (0, n - 1) else 84,
        })
    normalized = normalize_ai_vocal_notes(
        rebuilt,
        bar_ticks=bar_ticks,
        length_ticks=phrase["end_tick"],
        ppq=ppq,
        min_tick=phrase["start_tick"],
        max_end_tick=phrase["end_tick"],
    )
    if len(normalized) != n:
        return None
    return _bind_lyric_vocals(normalized, tokens, explicit_pinyins)


def _request_ai_melody(
    planner: RemotePlanner,
    phrases: list[dict],
    *,
    key: str,
    scale_mode: str,
    meter: tuple[int, int],
    tempo: int,
    low: int,
    high: int,
    feel: str,
    ppq: int,
    bar_ticks: int,
    hint: str = "",
    context_note: str = "",
) -> dict[str, list[dict]]:
    spec_lines = []
    for p in phrases:
        spec_lines.append(
            f"- {p['id']} [{p['section_label']}/{p['section_type']}] "
            f"tokens={p['tokens']} tones={p.get('tones', [])} "
            f"tick范围=[{p['start_tick']}, {p['sing_end_tick']}] (严格输出 {len(p['tokens'])} 个音符)"
        )
    feel_desc = {
        "lyrical": "抒情连贯，句尾与长音适当拖长，起伏柔和",
        "narrative": "叙事自然，接近说话语调起伏，一字一音为主",
        "rhythmic": "轻快富有律动，可多用八分音符切分推进",
    }.get(feel, "抒情连贯")
    extra = f"\n补充要求：{hint.strip()}" if hint.strip() else ""
    ctx = f"\n上下文参考：{context_note}" if context_note else ""
    prompt = (
        f"请为以下华语歌词谱写可唱性强、顺应汉语四声声调轮廓的单音人声主旋律。\n"
        f"调性：{key} {scale_mode}；速度：{tempo} BPM；拍号：{meter[0]}/{meter[1]}；PPQ={ppq}；每小节={bar_ticks} ticks\n"
        f"音域：MIDI {low}–{high}（主歌偏中低，副歌适当抬高 3–5 度增强张力）\n"
        f"旋律感：{feel_desc}{extra}{ctx}\n\n"
        f"约束：\n"
        f"1. 每句必须严格输出与 tokens 数量一致的音符对象（一一对应）。\n"
        f"2. 严格单音、无重叠，每个音符时值在八分音符({ppq // 2})到一小节({bar_ticks})之间。\n"
        f"3. 尽量顺应声调：阴平(1)平稳、阳平(2)上扬、上声(3)偏低避免大跳上行、去声(4)下行。\n\n"
        f"待谱曲乐句：\n" + "\n".join(spec_lines) + "\n\n"
        '只输出合法 JSON：{"phrases": [{"id": "phrase-1", "notes": [{"pitch": 64, "tick": 0, "duration": 480, "velocity": 86}, ...]}]}'
    )
    data = planner.chat_json([
        {"role": "system", "content": "你是专业华语流行作曲家。只输出合法 JSON 对象，不要 Markdown 或解释。"},
        {"role": "user", "content": prompt},
    ])
    raw_items = data.get("phrases")
    by_id: dict[str, list[dict]] = {}
    if isinstance(raw_items, list):
        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict):
                continue
            notes = item.get("notes")
            if not isinstance(notes, list):
                continue
            raw_id = str(item.get("id") or "").strip()
            if raw_id:
                by_id[raw_id] = notes
                m = re.search(r"(\d+)$", raw_id)
                if m:
                    by_id.setdefault(f"phrase-{m.group(1)}", notes)
            if idx < len(phrases):
                by_id.setdefault(phrases[idx]["id"], notes)
    return by_id


def _validate_meter(meter: list[int] | tuple[int, int] | None, fallback: tuple[int, int]) -> tuple[int, int]:
    if meter is None:
        return fallback
    if not isinstance(meter, (list, tuple)) or len(meter) != 2 or any(type(x) is not int for x in meter):
        raise ValueError("拍号必须是 [3, 4]、[4, 4] 或 [6, 8]。")
    tup = (meter[0], meter[1])
    if tup not in METERS:
        raise ValueError("拍号必须是 3/4、4/4 或 6/8。")
    return tup


def _next_vocal_role(tracks: list[dict]) -> str:
    used = {t.get("role") for t in tracks}
    idx = 1
    while f"track-{idx}" in used:
        idx += 1
    return f"track-{idx}"


def compose_vocal_from_lyrics(
    lyrics_text: str,
    *,
    plan: dict | None = None,
    existing_score: dict | None = None,
    planner: RemotePlanner | None = None,
    compose_mode: str = "ai",
    tempo: int | None = None,
    key: str | None = None,
    scale_mode: str | None = None,
    meter: list[int] | tuple[int, int] | None = None,
    style: str | None = None,
    vocal_range: str = "female",
    feel: str = "lyrical",
    voice_bank: str | None = None,
    target_track_role: str | None = None,
    hint: str = "",
) -> dict[str, Any]:
    """Compose a monophonic vocal track directly from a lyrics draft (AI preferred, local tone fallback)."""
    from .editing import validate_plan, validate_score

    if compose_mode not in ("ai", "local"):
        raise ValueError("compose_mode 必须是 ai 或 local。")
    if vocal_range not in VOCAL_RANGE_PRESETS:
        raise ValueError("vocal_range 预设无效。")
    if feel not in MELODY_FEELS:
        raise ValueError("feel 必须是 lyrical、narrative 或 rhythmic。")

    base_plan = copy.deepcopy(plan) if isinstance(plan, dict) else {
        "tempo": 90, "key": "C", "mode": "major", "meter": [4, 4],
        "bars": 8, "style": "pop", "tracks": [], "warnings": [],
    }
    chosen_tempo = int(base_plan.get("tempo", 90)) if tempo is None else tempo
    if type(chosen_tempo) is not int or not 40 <= chosen_tempo <= 220:
        raise ValueError("速度必须是 40–220 的整数。")
    chosen_mode = base_plan.get("mode", "major") if scale_mode is None else scale_mode
    if chosen_mode not in KEY_SIGNATURES:
        raise ValueError("调式必须是 major 或 minor。")
    chosen_key = base_plan.get("key", "C") if key is None else key
    if chosen_key not in KEY_SIGNATURES[chosen_mode]:
        raise ValueError("调性无效。")
    fallback_meter = tuple(base_plan.get("meter", [4, 4]))
    chosen_meter = _validate_meter(meter, fallback_meter if fallback_meter in METERS else (4, 4))
    chosen_style = base_plan.get("style", "pop") if style is None else style
    if chosen_style not in STYLES:
        raise ValueError("风格无效。")
    if voice_bank is not None and voice_bank != "":
        if not isinstance(voice_bank, str) or not VOICE_ID.fullmatch(voice_bank.strip()):
            raise ValueError("人声音源 ID 无效。")
        clean_bank: str | None = voice_bank.strip()
    else:
        clean_bank = None

    sections = parse_lyrics_draft_sections(lyrics_text)
    phrases, needed_bars = plan_phrase_bars(sections, meter=chosen_meter, ppq=PPQ, feel=feel, max_bars=32)
    bar_ticks = chosen_meter[0] * PPQ * 4 // chosen_meter[1]
    low, high = VOCAL_RANGE_PRESETS[vocal_range]
    scale_pitches = _scale_pitches_in_range(chosen_key, chosen_mode, low, high)
    tonic_pc = (PITCHES[chosen_key[0]] + {"#": 1, "b": -1, "": 0}[chosen_key[1:]]) % 12

    ai_by_phrase: dict[str, list[dict]] = {}
    used_mode = "local"
    fallback_reason: str | None = None

    if compose_mode == "ai":
        if planner is not None and getattr(planner, "api_key", ""):
            try:
                ai_by_phrase = _request_ai_melody(
                    planner,
                    phrases,
                    key=chosen_key,
                    scale_mode=chosen_mode,
                    meter=chosen_meter,
                    tempo=chosen_tempo,
                    low=low,
                    high=high,
                    feel=feel,
                    ppq=PPQ,
                    bar_ticks=bar_ticks,
                    hint=hint,
                )
                used_mode = "ai"
            except (RemotePlannerTimeout, RemotePlannerError) as error:
                used_mode = "local_fallback"
                fallback_reason = f"AI 谱曲不可用（{error}），已自动降级为本地四声声调轮廓谱曲。"
        else:
            used_mode = "local_fallback"
            fallback_reason = "远程模型未配置，已自动降级为本地四声声调轮廓谱曲。"

    composed_notes: list[dict] = []
    any_ai_aligned = False
    for p in phrases:
        aligned = None
        if used_mode == "ai" and p["id"] in ai_by_phrase:
            aligned = _align_ai_phrase_notes(
                ai_by_phrase[p["id"]],
                p,
                scale_pitches=scale_pitches,
                low=low,
                high=high,
                ppq=PPQ,
                bar_ticks=bar_ticks,
                feel=feel,
            )
            if aligned is not None:
                any_ai_aligned = True
        if aligned is None:
            aligned = _compose_phrase_local(
                p,
                scale_pitches=scale_pitches,
                tonic_pc=tonic_pc,
                ppq=PPQ,
                bar_ticks=bar_ticks,
                feel=feel,
                is_section_end=p["is_section_end"],
                is_song_end=p["is_song_end"],
            )
        composed_notes.extend(aligned)

    if used_mode == "ai" and not any_ai_aligned:
        used_mode = "local_fallback"
        fallback_reason = "AI 返回的旋律未包含有效音符，已自动降级为本地四声声调轮廓谱曲。"

    has_existing_score = isinstance(existing_score, dict) and isinstance(existing_score.get("tracks"), list)
    if has_existing_score:
        out_score = copy.deepcopy(existing_score)
        meter_changed = list(chosen_meter) != list(base_plan.get("meter", [4, 4]))
        out_bars = needed_bars if meter_changed else max(int(base_plan.get("bars", 8)), needed_bars)
        out_bars = min(32, max(1, out_bars))
        out_length = out_bars * bar_ticks
        if not meter_changed and any(
            n["tick"] + n["duration"] > out_length
            for t in out_score["tracks"]
            for n in t.get("notes", [])
        ):
            raise ValueError("工程小节数调整后无法容纳已有轨道音符。")
        out_score["ppq"] = PPQ
        out_score["length_ticks"] = out_length
        tracks = out_score["tracks"]

        target_track = None
        if target_track_role:
            target_track = next((t for t in tracks if t.get("role") == target_track_role), None)
            if target_track is None:
                raise ValueError(f"找不到目标人声轨道：{target_track_role}")
            if (target_track.get("instrument") or target_track.get("role")) != "vocal":
                raise ValueError("目标轨道不是人声轨道。")
        else:
            target_track = next((t for t in tracks if (t.get("instrument") or t.get("role")) == "vocal"), None)

        if target_track is None:
            pitched_count = sum(1 for t in tracks if (t.get("instrument") or t.get("role")) != "drums")
            if pitched_count >= len(PITCHED_CHANNELS):
                raise ValueError(f"最多只能包含 {len(PITCHED_CHANNELS)} 条音高乐器轨道，无法再新增人声轨。")
            role = _next_vocal_role(tracks)
            target_track = {
                "role": role,
                "name": "主唱",
                "notes": [],
                "instrument": "vocal",
                "muted": False,
                "voice_engine": "diffsinger" if clean_bank else "synth",
                "voice_bank": clean_bank,
                "root_pitch": 60,
            }
            tracks.insert(0, target_track)
        else:
            role = target_track["role"]
            if clean_bank is not None:
                target_track["voice_bank"] = clean_bank
                target_track["voice_engine"] = "diffsinger"
            elif target_track.get("voice_engine") is None:
                target_track["voice_engine"] = "diffsinger" if target_track.get("voice_bank") else "synth"
            target_track.setdefault("root_pitch", 60)
    else:
        out_bars = needed_bars
        out_length = out_bars * bar_ticks
        role = "track-1"
        target_track = {
            "role": role,
            "name": "主唱",
            "notes": [],
            "instrument": "vocal",
            "muted": False,
            "voice_engine": "diffsinger" if clean_bank else "synth",
            "voice_bank": clean_bank,
            "root_pitch": 60,
        }
        out_score = {"ppq": PPQ, "length_ticks": out_length, "tracks": [target_track]}

    final_notes = normalize_ai_vocal_notes(
        composed_notes,
        bar_ticks=bar_ticks,
        length_ticks=out_length,
        ppq=PPQ,
    )
    final_notes = enforce_vocal_monophony(final_notes)
    for idx, note in enumerate(final_notes, 1):
        note["id"] = f"{role}-{idx}"
    target_track["notes"] = final_notes

    out_plan = {
        **base_plan,
        "tempo": chosen_tempo,
        "key": chosen_key,
        "mode": chosen_mode,
        "meter": list(chosen_meter),
        "bars": out_bars,
        "style": chosen_style,
        "tracks": [t["role"] for t in out_score["tracks"]],
        "warnings": list(base_plan.get("warnings") or []),
    }
    validate_plan(out_plan, editable=True)
    validate_score(out_plan, out_score)
    return {
        "plan": out_plan,
        "score": out_score,
        "track_role": role,
        "mode": used_mode,
        "fallback_reason": fallback_reason,
        "phrases_count": len(phrases),
        "note_count": len(final_notes),
    }


def recompose_vocal_phrase(
    plan: dict,
    score: dict,
    *,
    track_role: str,
    phrase_id: str | None = None,
    phrase_index: int | None = None,
    hint: str = "",
    compose_mode: str = "ai",
    vocal_range: str = "auto",
    feel: str = "lyrical",
    variant_seed: int = 1,
    planner: RemotePlanner | None = None,
) -> dict[str, Any]:
    """Recompose the melody of a single vocal phrase while keeping all other phrases untouched."""
    from .editing import validate_plan, validate_score

    if compose_mode not in ("ai", "local"):
        raise ValueError("compose_mode 必须是 ai 或 local。")
    if vocal_range not in VOCAL_RANGE_PRESETS:
        raise ValueError("vocal_range 预设无效。")
    if feel not in MELODY_FEELS:
        raise ValueError("feel 必须是 lyrical、narrative 或 rhythmic。")

    out_plan = copy.deepcopy(plan)
    out_score = copy.deepcopy(score)
    track = next((t for t in out_score.get("tracks", []) if t.get("role") == track_role), None)
    if track is None:
        raise ValueError(f"找不到人声轨道：{track_role}")
    if (track.get("instrument") or track.get("role")) != "vocal":
        raise ValueError("只有人声轨道支持单句重谱。")

    ppq = int(out_score.get("ppq", PPQ))
    eighth = max(1, ppq // 2)
    bar_ticks = int(out_plan["meter"][0]) * ppq * 4 // int(out_plan["meter"][1])
    length_ticks = int(out_score["length_ticks"])

    phrases = segment_vocal_phrases(track.get("notes", []), float(out_plan.get("tempo", 120)), ppq)
    if not phrases:
        raise ValueError("当前人声轨没有可重谱的乐句。")

    target_idx: int | None = None
    if phrase_id:
        target_idx = next((i for i, p in enumerate(phrases) if p["id"] == phrase_id), None)
    elif phrase_index is not None:
        if 0 <= phrase_index < len(phrases):
            target_idx = phrase_index
    if target_idx is None:
        raise ValueError("找不到要重谱的目标乐句。")

    target_phrase = phrases[target_idx]
    target_note_ids = {n["id"] for n in target_phrase["notes"]}
    kept_notes = [copy.deepcopy(n) for n in track["notes"] if n["id"] not in target_note_ids]
    used_ids = {n["id"] for n in kept_notes}

    prev_phrase = phrases[target_idx - 1] if target_idx > 0 else None
    next_phrase = phrases[target_idx + 1] if target_idx + 1 < len(phrases) else None
    min_bound = (int(prev_phrase["end_tick"]) + eighth) if prev_phrase else 0
    max_bound = (int(next_phrase["start_tick"]) - eighth) if next_phrase else length_ticks

    n_tokens = len(target_phrase["notes"])
    window_start = max(min_bound, (int(target_phrase["start_tick"]) // eighth) * eighth)
    window_end = min(max_bound, max(int(target_phrase["end_tick"]), ((int(target_phrase["end_tick"]) + bar_ticks - 1) // bar_ticks) * bar_ticks))
    if (window_end - window_start) // eighth < n_tokens:
        window_start = int(target_phrase["start_tick"])
        window_end = int(next_phrase["start_tick"]) if next_phrase else length_ticks
    if (window_end - window_start) // eighth < n_tokens:
        window_start = min_bound
        window_end = max_bound

    tokens: list[str] = []
    explicit_pinyins: list[str] = []
    for n in target_phrase["notes"]:
        vocal = n.get("vocal") or {}
        lyric = str(vocal.get("lyric") or "").strip() or "啦"
        tokens.append("-" if lyric == "ー" else lyric)
        explicit_pinyins.append(str(vocal.get("pinyin") or "").strip())

    # If the user chose 'auto', center around the track's existing range with generous headroom.
    if vocal_range == "auto":
        pitches = [int(n["pitch"]) for n in track["notes"]]
        low = max(43, min(pitches) - 5)
        high = min(84, max(pitches) + 5)
    else:
        low, high = VOCAL_RANGE_PRESETS[vocal_range]
    key = out_plan["key"]
    scale_mode = out_plan["mode"]
    scale_pitches = _scale_pitches_in_range(key, scale_mode, low, high)
    tonic_pc = (PITCHES[key[0]] + {"#": 1, "b": -1, "": 0}[key[1:]]) % 12

    gap_ticks = eighth if (window_end - window_start) // eighth > n_tokens else 0
    sing_end = max(window_start + n_tokens * eighth, window_end - gap_ticks)
    phrase_spec = {
        "id": target_phrase["id"],
        "index": target_idx,
        "section_label": "乐句",
        "section_type": "verse",
        "text": "".join(tokens),
        "tokens": tokens,
        "tones": [_token_tone(tok) for tok in tokens],
        "start_tick": window_start,
        "end_tick": window_end,
        "sing_end_tick": min(window_end, sing_end),
    }

    ctx_parts = []
    if prev_phrase:
        ctx_parts.append(f"前句尾音 MIDI={prev_phrase['notes'][-1]['pitch']}")
    if next_phrase:
        ctx_parts.append(f"后句首音 MIDI={next_phrase['notes'][0]['pitch']}")
    ctx_note = "，".join(ctx_parts)

    used_mode = "local"
    fallback_reason: str | None = None
    replacement: list[dict] | None = None

    if compose_mode == "ai":
        if planner is not None and getattr(planner, "api_key", ""):
            try:
                ai_map = _request_ai_melody(
                    planner,
                    [phrase_spec],
                    key=key,
                    scale_mode=scale_mode,
                    meter=tuple(out_plan["meter"]),
                    tempo=int(out_plan["tempo"]),
                    low=low,
                    high=high,
                    feel=feel,
                    ppq=ppq,
                    bar_ticks=bar_ticks,
                    hint=hint or "给出与前次不同、更自然动听的新旋律走向",
                    context_note=ctx_note,
                )
                if target_phrase["id"] in ai_map:
                    replacement = _align_ai_phrase_notes(
                        ai_map[target_phrase["id"]],
                        phrase_spec,
                        scale_pitches=scale_pitches,
                        low=low,
                        high=high,
                        ppq=ppq,
                        bar_ticks=bar_ticks,
                        feel=feel,
                        variant_seed=variant_seed,
                        explicit_pinyins=explicit_pinyins,
                    )
                if replacement is not None:
                    used_mode = "ai"
                else:
                    used_mode = "local_fallback"
                    fallback_reason = "AI 未返回有效乐句音符，已自动降级为本地四声重谱。"
            except (RemotePlannerTimeout, RemotePlannerError) as error:
                used_mode = "local_fallback"
                fallback_reason = f"AI 单句重谱不可用（{error}），已自动降级为本地四声重谱。"
        else:
            used_mode = "local_fallback"
            fallback_reason = "远程模型未配置，已自动降级为本地四声重谱。"

    if replacement is None:
        replacement = _compose_phrase_local(
            phrase_spec,
            scale_pitches=scale_pitches,
            tonic_pc=tonic_pc,
            ppq=ppq,
            bar_ticks=bar_ticks,
            feel=feel,
            is_section_end=(target_idx == len(phrases) - 1),
            is_song_end=(target_idx == len(phrases) - 1),
            variant_seed=variant_seed,
            explicit_pinyins=explicit_pinyins,
        )

    id_seq = 1
    final_replacement: list[dict] = []
    for note in replacement:
        while f"{track_role}-p{target_idx + 1}-{id_seq}" in used_ids:
            id_seq += 1
        note_id = f"{track_role}-p{target_idx + 1}-{id_seq}"
        used_ids.add(note_id)
        final_replacement.append({**note, "id": note_id})

    track["notes"] = sorted(kept_notes + final_replacement, key=lambda n: (int(n["tick"]), int(n["pitch"])))
    validate_plan(out_plan, editable=True)
    validate_score(out_plan, out_score)
    return {
        "plan": out_plan,
        "score": out_score,
        "phrase_id": target_phrase["id"],
        "mode": used_mode,
        "fallback_reason": fallback_reason,
    }
