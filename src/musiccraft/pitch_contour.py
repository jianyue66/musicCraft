"""Musical context-aware pitch envelope synthesis and sparse-anchor interpolation."""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING

from pypinyin import Style, lazy_pinyin

from .vocal_compile import segment_vocal_phrases
from .voice import PITCH_ENVELOPE_SIZE

if TYPE_CHECKING:
    from .remote_planner import RemotePlanner

CONTOUR_STYLES = ("natural", "ballad", "cry", "rnb", "opera", "clean")
MIN_CENTS = -1200
MAX_CENTS = 1200

_STYLE_PARAMS: dict[str, dict[str, float]] = {
    "natural": {
        "scoop": -110.0,
        "glide_gain": 38.0,
        "max_glide": 280.0,
        "fall": -80.0,
        "tone_gain": 26.0,
        "vib_amp": 22.0,
        "vib_rate": 5.2,
    },
    "ballad": {
        "scoop": -165.0,
        "glide_gain": 48.0,
        "max_glide": 360.0,
        "fall": -155.0,
        "tone_gain": 30.0,
        "vib_amp": 34.0,
        "vib_rate": 4.8,
    },
    "cry": {
        "scoop": -210.0,
        "glide_gain": 54.0,
        "max_glide": 400.0,
        "fall": -190.0,
        "tone_gain": 32.0,
        "vib_amp": 42.0,
        "vib_rate": 5.6,
    },
    "rnb": {
        "scoop": -145.0,
        "glide_gain": 46.0,
        "max_glide": 340.0,
        "fall": -110.0,
        "tone_gain": 22.0,
        "vib_amp": 28.0,
        "vib_rate": 5.4,
    },
    "opera": {
        "scoop": -240.0,
        "glide_gain": 60.0,
        "max_glide": 440.0,
        "fall": -170.0,
        "tone_gain": 42.0,
        "vib_amp": 38.0,
        "vib_rate": 6.2,
    },
}


def _clamp_cents(value: float) -> int:
    return max(MIN_CENTS, min(MAX_CENTS, int(round(value))))


def validate_anchors(
    anchors: object,
    *,
    error_cls: type[Exception] = ValueError,
) -> list[tuple[float, float]]:
    """Validate and normalize sparse `[t, cents]` control points over `0.0..1.0`."""
    if not isinstance(anchors, list) or not 1 <= len(anchors) <= 32:
        raise error_cls("包络锚点必须包含 1–32 个 [时间位置, 音分] 点。")
    parsed: list[tuple[float, float]] = []
    for point in anchors:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise error_cls("每个包络锚点必须是长度为 2 的 [t, cents] 数组。")
        raw_t, raw_c = point
        if type(raw_t) not in (int, float) or not math.isfinite(raw_t) or not 0.0 <= float(raw_t) <= 1.0:
            raise error_cls("包络锚点时间位置 t 必须在 0.0–1.0 之间。")
        if (
            type(raw_c) not in (int, float)
            or not math.isfinite(raw_c)
            or not MIN_CENTS <= float(raw_c) <= MAX_CENTS
        ):
            raise error_cls("包络锚点音分值必须在 -1200–1200 之间。")
        parsed.append((float(raw_t), float(raw_c)))

    parsed.sort(key=lambda item: item[0])
    deduped: list[tuple[float, float]] = []
    for t_val, c_val in parsed:
        if deduped and abs(t_val - deduped[-1][0]) < 1e-6:
            deduped[-1] = (t_val, c_val)
        else:
            deduped.append((t_val, c_val))

    if deduped[0][0] > 0.0:
        deduped.insert(0, (0.0, deduped[0][1]))
    if deduped[-1][0] < 1.0:
        deduped.append((1.0, deduped[-1][1]))
    if len(deduped) == 1:
        deduped.append((1.0, deduped[0][1]))
    return deduped


def _pchip_derivatives(xs: list[float], ys: list[float]) -> list[float]:
    n = len(xs)
    if n == 2:
        slope = (ys[1] - ys[0]) / max(1e-9, xs[1] - xs[0])
        return [slope, slope]

    h = [max(1e-9, xs[i + 1] - xs[i]) for i in range(n - 1)]
    delta = [(ys[i + 1] - ys[i]) / h[i] for i in range(n - 1)]
    d = [0.0] * n

    for i in range(1, n - 1):
        if delta[i - 1] == 0.0 or delta[i] == 0.0 or (delta[i - 1] > 0.0) != (delta[i] > 0.0):
            d[i] = 0.0
        else:
            w1 = 2.0 * h[i] + h[i - 1]
            w2 = h[i] + 2.0 * h[i - 1]
            d[i] = (w1 + w2) / (w1 / delta[i - 1] + w2 / delta[i])

    def _edge_slope(h0: float, h1: float, d0: float, d1: float) -> float:
        slope = ((2.0 * h0 + h1) * d0 - h0 * d1) / max(1e-9, h0 + h1)
        if (slope > 0.0) != (d0 > 0.0) or d0 == 0.0:
            return 0.0
        if abs(slope) > 3.0 * abs(d0):
            return 3.0 * d0
        return slope

    d[0] = _edge_slope(h[0], h[1], delta[0], delta[1])
    d[-1] = _edge_slope(h[-1], h[-2], delta[-1], delta[-2])
    return d


def interpolate_anchors_pchip(
    anchors: object,
    *,
    size: int = PITCH_ENVELOPE_SIZE,
    intensity: float = 1.0,
    error_cls: type[Exception] = ValueError,
) -> list[int]:
    """Interpolate sparse `[t, cents]` anchors into a smooth monotone-cubic 65-point envelope."""
    knots = validate_anchors(anchors, error_cls=error_cls)
    xs = [k[0] for k in knots]
    ys = [k[1] for k in knots]
    derivs = _pchip_derivatives(xs, ys)

    out: list[int] = []
    seg = 0
    last_idx = max(1, size - 1)
    for idx in range(size):
        t = idx / last_idx
        while seg + 1 < len(xs) - 1 and t > xs[seg + 1]:
            seg += 1
        x0, x1 = xs[seg], xs[seg + 1]
        h = max(1e-9, x1 - x0)
        u = max(0.0, min(1.0, (t - x0) / h))
        u2 = u * u
        u3 = u2 * u
        h00 = 2.0 * u3 - 3.0 * u2 + 1.0
        h10 = u3 - 2.0 * u2 + u
        h01 = -2.0 * u3 + 3.0 * u2
        h11 = u3 - u2
        val = h00 * ys[seg] + h10 * h * derivs[seg] + h01 * ys[seg + 1] + h11 * h * derivs[seg + 1]
        out.append(_clamp_cents(val * intensity))
    return out


def extract_mandarin_tone(lyric: str, pinyin: str = "") -> int | None:
    """Extract Mandarin lexical tone (1–4) from explicit pinyin or the first CJK character."""
    clean_lyric = (lyric or "").strip()
    if not clean_lyric or clean_lyric in {"-", "ー"}:
        return None
    if pinyin:
        m = re.search(r"([1-4])(?![0-9])", pinyin.strip())
        if m:
            return int(m.group(1))
    for ch in clean_lyric:
        if "\u3400" <= ch <= "\u9fff" or "\uf900" <= ch <= "\ufaff":
            py = lazy_pinyin(ch, style=Style.TONE3, neutral_tone_with_five=True)
            if py and py[0] and py[0][-1] in "1234":
                return int(py[0][-1])
            return None
    return None


def _merge_anchor_layers(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    ordered = sorted(points, key=lambda item: item[0])
    merged: list[tuple[float, float]] = []
    for t_val, c_val in ordered:
        t_clamped = max(0.0, min(1.0, t_val))
        if merged and abs(t_clamped - merged[-1][0]) < 0.045:
            prev_t, prev_c = merged[-1]
            if prev_t in (0.0, 1.0):
                merged[-1] = (prev_t, max(MIN_CENTS, min(MAX_CENTS, prev_c + c_val)))
            elif t_clamped in (0.0, 1.0):
                merged[-1] = (t_clamped, max(MIN_CENTS, min(MAX_CENTS, prev_c + c_val)))
            else:
                merged[-1] = ((prev_t + t_clamped) * 0.5, max(MIN_CENTS, min(MAX_CENTS, prev_c + c_val)))
        else:
            merged.append((t_clamped, max(MIN_CENTS, min(MAX_CENTS, c_val))))
    if not merged or merged[0][0] > 0.0:
        merged.insert(0, (0.0, 0.0))
    if merged[-1][0] < 1.0:
        merged.append((1.0, 0.0))
    return merged


def synthesize_note_pitch_envelope(
    note: dict,
    *,
    prev_note: dict | None = None,
    next_note: dict | None = None,
    is_phrase_start: bool = False,
    is_phrase_end: bool = False,
    style: str = "natural",
    intensity: float = 1.0,
    tempo: float = 120.0,
    ppq: int = 480,
    anchors: object | None = None,
    error_cls: type[Exception] = ValueError,
) -> list[int]:
    """Generate a smooth 65-point pitch envelope for one vocal note."""
    if style not in CONTOUR_STYLES:
        raise error_cls(f"音高包络风格无效：{style}。")
    if type(intensity) not in (int, float) or not math.isfinite(intensity) or not 0.1 <= float(intensity) <= 2.0:
        raise error_cls("包络强度 intensity 必须在 0.1–2.0 之间。")
    scale = float(intensity)

    if style == "clean":
        return [0] * PITCH_ENVELOPE_SIZE

    if anchors is not None:
        return interpolate_anchors_pchip(anchors, intensity=scale, error_cls=error_cls)

    cfg = _STYLE_PARAMS[style]
    safe_tempo = max(20.0, float(tempo))
    safe_ppq = max(1, int(ppq))
    dur_ticks = max(1, int(note.get("duration", safe_ppq)))
    dur_sec = max(0.05, dur_ticks * 60.0 / safe_tempo / safe_ppq)
    pitch = int(note["pitch"])
    vocal = note.get("vocal") if isinstance(note.get("vocal"), dict) else {}
    lyric = str(vocal.get("lyric") or "").strip()
    pinyin = str(vocal.get("pinyin") or "").strip()
    is_sustain = lyric in {"-", "ー"}

    points: list[tuple[float, float]] = [(0.0, 0.0), (1.0, 0.0)]
    settle_t = min(0.32, max(0.14, 0.13 / dur_sec))
    max_link_gap = max(120, safe_ppq // 2)

    # 1. Neighbor interval portamento & phrase onset scoop
    if prev_note is not None:
        gap = int(note["tick"]) - (int(prev_note["tick"]) + max(1, int(prev_note.get("duration", 1))))
        if gap <= max_link_gap:
            delta = pitch - int(prev_note["pitch"])
            if abs(delta) >= 2:
                glide = max(-cfg["max_glide"], min(cfg["max_glide"], -delta * cfg["glide_gain"]))
                points.append((0.0, glide))
                points.append((settle_t, 0.0))
            elif is_phrase_start:
                points.append((0.0, cfg["scoop"]))
                points.append((settle_t, 0.0))
            elif is_sustain and delta == 0:
                points.append((0.0, -28.0))
                points.append((min(0.22, settle_t), 0.0))
        elif is_phrase_start:
            points.append((0.0, cfg["scoop"]))
            points.append((settle_t, 0.0))
    elif is_phrase_start:
        points.append((0.0, cfg["scoop"]))
        points.append((settle_t, 0.0))

    # 2. Style onset inflections (cry sob / opera swoop)
    if style == "cry" and (is_phrase_start or dur_sec >= 0.42):
        points.append((min(0.24, settle_t * 0.72), 85.0))
        points.append((min(0.38, settle_t + 0.10), -25.0))
    elif style == "opera" and (is_phrase_start or dur_sec >= 0.35):
        points.append((min(0.30, settle_t + 0.07), 115.0))
        points.append((0.46, 0.0))

    # 3. Mandarin tone micro-contour on sufficiently long non-sustain syllables
    tone = None if is_sustain else extract_mandarin_tone(lyric, pinyin)
    tg = cfg["tone_gain"]
    if tone is not None and dur_sec >= 0.18:
        if tone == 2:
            points.append((0.30, -tg * 0.75))
            points.append((0.58, tg * 0.85))
        elif tone == 3:
            points.append((0.36, -tg * 1.35))
            points.append((0.68, tg * 0.45))
        elif tone == 4:
            points.append((0.18, tg * 1.05))
            points.append((0.52, -tg * 0.55))

    # 4. Mid/late melismatic ornaments (R&B riff / Opera turn) on longer notes
    if style == "rnb" and dur_sec >= 0.45:
        direction = -1.0 if (next_note and int(next_note["pitch"]) < pitch) else 1.0
        points.extend([
            (0.52, 0.0),
            (0.64, 145.0 * direction),
            (0.76, -85.0 * direction),
            (0.88, 0.0),
        ])
    elif style == "opera" and dur_sec >= 0.48:
        points.extend([
            (0.58, 0.0),
            (0.70, 165.0),
            (0.82, -70.0),
        ])

    # 5. Phrase release fall or anticipatory transition to next note
    if is_phrase_end and dur_sec >= 0.28:
        points.append((0.72, 0.0))
        points.append((1.0, cfg["fall"]))
    elif next_note is not None:
        gap_next = int(next_note["tick"]) - (int(note["tick"]) + dur_ticks)
        if gap_next <= max_link_gap:
            next_delta = int(next_note["pitch"]) - pitch
            if abs(next_delta) >= 2:
                tail = max(-180.0, min(180.0, next_delta * 20.0))
                points.append((0.84, 0.0))
                points.append((1.0, tail))

    merged = _merge_anchor_layers(points)
    base_curve = interpolate_anchors_pchip(merged, intensity=1.0, error_cls=error_cls)

    # 6. Adaptive delayed vibrato for longer sustained notes
    vib_amp = cfg["vib_amp"]
    vib_rate = cfg["vib_rate"]
    enable_vib = vib_amp > 0.0 and (dur_sec >= 0.42 or (is_phrase_end and dur_sec >= 0.32))
    vib_start = min(dur_sec * 0.45, 0.22)
    out: list[int] = []
    last_idx = PITCH_ENVELOPE_SIZE - 1
    for i in range(PITCH_ENVELOPE_SIZE):
        val = float(base_curve[i])
        if enable_vib:
            t_norm = i / last_idx
            t_sec = t_norm * dur_sec
            if t_sec > vib_start:
                ramp_in = min(1.0, (t_sec - vib_start) / 0.14)
                taper_out = min(1.0, (1.0 - t_norm) / 0.16) if is_phrase_end else 1.0
                vib = vib_amp * ramp_in * taper_out * math.sin(2.0 * math.pi * vib_rate * (t_sec - vib_start))
                val += vib
        out.append(_clamp_cents(val * scale))
    return out


def generate_track_pitch_envelopes(
    notes: list[dict],
    *,
    target_ids: set[str] | None = None,
    style: str = "natural",
    intensity: float = 1.0,
    tempo: float = 120.0,
    ppq: int = 480,
    shared_anchors: object | None = None,
    notes_anchors: dict[str, object] | None = None,
    error_cls: type[Exception] = ValueError,
) -> dict[str, list[int]]:
    """Synthesize phrase-aware 65-point pitch envelopes for target vocal notes."""
    if not notes:
        return {}
    phrases = segment_vocal_phrases(notes, tempo, ppq)
    result: dict[str, list[int]] = {}
    for phrase in phrases:
        p_notes = phrase["notes"]
        for idx, note in enumerate(p_notes):
            nid = str(note.get("id") or "")
            if target_ids is not None and nid not in target_ids:
                continue
            prev_note = p_notes[idx - 1] if idx > 0 else None
            next_note = p_notes[idx + 1] if idx + 1 < len(p_notes) else None
            note_anchors = notes_anchors.get(nid) if notes_anchors else None
            if note_anchors is None:
                note_anchors = shared_anchors
            result[nid] = synthesize_note_pitch_envelope(
                note,
                prev_note=prev_note,
                next_note=next_note,
                is_phrase_start=(idx == 0),
                is_phrase_end=(idx == len(p_notes) - 1),
                style=style,
                intensity=intensity,
                tempo=tempo,
                ppq=ppq,
                anchors=note_anchors,
                error_cls=error_cls,
            )
    return result


def ai_plan_pitch_envelopes(
    planner: "RemotePlanner",
    notes: list[dict],
    *,
    target_ids: set[str] | None = None,
    style: str = "natural",
    intensity: float = 1.0,
    hint: str = "",
    tempo: float = 120.0,
    ppq: int = 480,
) -> dict:
    """Use RemotePlanner to choose contour style/intensity and optional sparse anchors for key notes."""
    ordered = sorted(notes, key=lambda n: (int(n["tick"]), int(n["pitch"])))
    sec_per_tick = 60.0 / max(20.0, float(tempo)) / max(1, int(ppq))
    selected = [n for n in ordered if target_ids is None or str(n.get("id")) in target_ids]
    compact_notes = []
    for n in selected[:48]:
        vocal = n.get("vocal") if isinstance(n.get("vocal"), dict) else {}
        compact_notes.append({
            "id": str(n.get("id")),
            "pitch": int(n["pitch"]),
            "dur_sec": round(max(0.05, int(n["duration"]) * sec_per_tick), 3),
            "lyric": str(vocal.get("lyric") or ""),
        })

    data = planner.chat_json([
        {
            "role": "system",
            "content": (
                "你是人声唱腔与音高包络导演。只输出合法 JSON："
                "{\"style\":\"natural|ballad|cry|rnb|opera\",\"intensity\":1.0,"
                "\"notes_anchors\":{\"note-id\":[[0.0,-180],[0.25,0],[1.0,-120]]},\"summary\":\"简短说明\"}。"
                "anchors 中 t 在 0.0–1.0，cents 在 -1200..1200，仅需对关键长音或装饰音给出 3–6 个锚点。"
            ),
        },
        {
            "role": "user",
            "content": (
                f"默认风格：{style}，默认强度：{intensity}，用户要求：{hint or '自然流畅、富有人声表现力'}。\n"
                f"目标人声音符：{compact_notes}"
            ),
        },
    ])

    chosen_style = data.get("style") if data.get("style") in CONTOUR_STYLES else style
    raw_intensity = data.get("intensity", intensity)
    chosen_intensity = (
        max(0.1, min(2.0, float(raw_intensity)))
        if type(raw_intensity) in (int, float) and math.isfinite(raw_intensity)
        else intensity
    )
    raw_anchors = data.get("notes_anchors")
    valid_anchors: dict[str, object] = {}
    if isinstance(raw_anchors, dict):
        for nid, pts in raw_anchors.items():
            try:
                validate_anchors(pts)
                valid_anchors[str(nid)] = pts
            except ValueError:
                continue

    envelopes = generate_track_pitch_envelopes(
        notes,
        target_ids=target_ids,
        style=chosen_style,
        intensity=chosen_intensity,
        tempo=tempo,
        ppq=ppq,
        notes_anchors=valid_anchors,
    )
    return {
        "envelopes": envelopes,
        "style": chosen_style,
        "intensity": chosen_intensity,
        "summary": str(data.get("summary") or "").strip(),
    }
