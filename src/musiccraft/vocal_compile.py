"""Compile vocal track notes into DiffSinger-compatible phrases, phonemes, and F0 curves."""

from __future__ import annotations

import hashlib
import json
import math
import re

from pypinyin import Style, lazy_pinyin

VOCAL_RENDER_VERSION = 10
LEGATO_GAP_TICKS = 120

MANDARIN_INITIALS = (
    "zh", "ch", "sh", "b", "p", "m", "f", "d", "t", "n", "l",
    "g", "k", "h", "j", "q", "x", "r", "z", "c", "s", "y", "w",
)


def segment_vocal_phrases(
    notes: list[dict],
    tempo: float,
    ppq: int = 480,
    *,
    voice_bank: str | None = None,
    root_pitch: int = 60,
    max_phrase_seconds: float = 12.0,
    min_gap_ticks: int = 240,
) -> list[dict]:
    """Split a vocal track's notes into time-ordered phrases and compute deterministic content hashes."""
    if not notes:
        return []

    sorted_notes = sorted(notes, key=lambda n: (int(n["tick"]), int(n["pitch"])))
    seconds_per_tick = 60.0 / max(20.0, float(tempo)) / max(1, int(ppq))

    phrases: list[dict] = []
    current_notes: list[dict] = []
    phrase_start = 0
    phrase_end = 0

    for note in sorted_notes:
        tick = int(note["tick"])
        duration = max(1, int(note.get("duration", 1)))
        end_tick = tick + duration

        if not current_notes:
            phrase_start = tick
            phrase_end = end_tick
            current_notes = [note]
            continue

        gap = tick - phrase_end
        projected_sec = (max(phrase_end, end_tick) - phrase_start) * seconds_per_tick
        if gap >= min_gap_ticks or projected_sec > max_phrase_seconds:
            phrases.append(_build_phrase_record(len(phrases), phrase_start, phrase_end, current_notes, seconds_per_tick, voice_bank, root_pitch, tempo, ppq))
            phrase_start = tick
            phrase_end = end_tick
            current_notes = [note]
        else:
            phrase_end = max(phrase_end, end_tick)
            current_notes.append(note)

    if current_notes:
        phrases.append(_build_phrase_record(len(phrases), phrase_start, phrase_end, current_notes, seconds_per_tick, voice_bank, root_pitch, tempo, ppq))

    return phrases


def _build_phrase_record(
    index: int,
    start_tick: int,
    end_tick: int,
    notes: list[dict],
    seconds_per_tick: float,
    voice_bank: str | None,
    root_pitch: int,
    tempo: float,
    ppq: int,
) -> dict:
    payload = {
        "render_version": VOCAL_RENDER_VERSION,
        "voice_bank": voice_bank,
        "root_pitch": root_pitch,
        "tempo": round(float(tempo), 3),
        "ppq": ppq,
        "notes": [
            {
                "tick": int(n["tick"]) - start_tick,
                "duration": int(n.get("duration", 1)),
                "pitch": int(n["pitch"]),
                "velocity": int(n.get("velocity", 100)),
                "vocal": n.get("vocal") or {},
            }
            for n in notes
        ],
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
    lyrics = [str((n.get("vocal") or {}).get("lyric") or "").strip() or "♪" for n in notes]
    preview = "".join(lyrics)[:24]
    return {
        "id": f"phrase-{index + 1}",
        "index": index,
        "start_tick": start_tick,
        "end_tick": end_tick,
        "start_sec": round(start_tick * seconds_per_tick, 4),
        "end_sec": round(end_tick * seconds_per_tick, 4),
        "notes": notes,
        "hash": digest,
        "text_preview": preview,
    }


def _syllable_for_lyric(lyric: str, explicit_pinyin: str) -> str:
    raw = (explicit_pinyin or "").strip().lower()
    if not raw:
        if any("\u3400" <= ch <= "\u9fff" or "\uf900" <= ch <= "\ufaff" for ch in lyric):
            raw = "".join(lazy_pinyin(lyric, style=Style.NORMAL, v_to_u=True)).lower()
        else:
            raw = lyric.strip().lower()
    raw = re.sub(r"([a-züê])[0-5](?![0-9])", r"\1", raw)
    return re.sub(r"[^a-züê]", "", raw)


def _split_pinyin(syllable: str, dsdict: dict | None = None) -> list[str]:
    if not syllable:
        return ["a"]
    entries = dsdict.get("entries") if isinstance(dsdict, dict) else None
    if isinstance(entries, dict) and syllable in entries:
        mapped = entries[syllable]
        if isinstance(mapped, list) and mapped:
            return [str(p) for p in mapped]
        if isinstance(mapped, str) and mapped.strip():
            return mapped.strip().split()
    for initial in MANDARIN_INITIALS:
        if syllable.startswith(initial):
            final = syllable[len(initial):]
            return [initial, final] if final else [initial]
    return [syllable]


def compile_phrase_phonemes(notes: list[dict], dsdict: dict | None = None) -> list[dict]:
    """Compile a sorted phrase's vocal notes into aligned phoneme/rest segments."""
    if not notes:
        return []

    result: list[dict] = []
    cursor_tick = int(notes[0]["tick"])
    last_vowel = "a"

    for idx, note in enumerate(notes):
        tick = int(note["tick"])
        duration = max(1, int(note.get("duration", 1)))
        pitch = int(note["pitch"])
        vocal = note.get("vocal") or {}
        lyric = str(vocal.get("lyric") or "").strip()
        explicit_pinyin = str(vocal.get("pinyin") or "").strip()

        if tick > cursor_tick:
            result.append({
                "phoneme": "SP",
                "duration_ticks": tick - cursor_tick,
                "midi_pitch": pitch,
                "note_index": None,
                "is_rest": True,
            })
            cursor_tick = tick

        if lyric in {"-", "ー"}:
            result.append({
                "phoneme": last_vowel,
                "duration_ticks": duration,
                "midi_pitch": pitch,
                "note_index": idx,
                "is_rest": False,
            })
            cursor_tick = max(cursor_tick, tick + duration)
            continue

        syllable = _syllable_for_lyric(lyric, explicit_pinyin)
        parts = _split_pinyin(syllable, dsdict)
        if len(parts) >= 2 and duration >= 8:
            init_ticks = min(max(1, duration // 5), 120)
            final_ticks = max(1, duration - init_ticks)
            result.append({
                "phoneme": parts[0],
                "duration_ticks": init_ticks,
                "midi_pitch": pitch,
                "note_index": idx,
                "is_rest": False,
            })
            result.append({
                "phoneme": parts[1],
                "duration_ticks": final_ticks,
                "midi_pitch": pitch,
                "note_index": idx,
                "is_rest": False,
            })
            last_vowel = parts[1]
        else:
            phoneme = parts[0]
            result.append({
                "phoneme": phoneme,
                "duration_ticks": duration,
                "midi_pitch": pitch,
                "note_index": idx,
                "is_rest": False,
            })
            last_vowel = phoneme
        cursor_tick = max(cursor_tick, tick + duration)

    return result


def _envelope_at(envelope: list | None, progress: float) -> float:
    if not envelope:
        return 0.0
    last = len(envelope) - 1
    if last <= 0:
        return float(envelope[0])
    pos = max(0.0, min(1.0, progress)) * last
    idx = int(pos)
    nxt = min(idx + 1, last)
    return float(envelope[idx]) + (float(envelope[nxt]) - float(envelope[idx])) * (pos - idx)


def compile_phrase_words(notes: list[dict], *, legato_gap_ticks: int = LEGATO_GAP_TICKS) -> list[dict]:
    """Compile a sorted phrase's vocal notes into structured word/rest/sustain records.

    Micro-gaps shorter than `legato_gap_ticks` are absorbed into the preceding non-rest
    word so staccato tracks sing legato and trailing '-' sustains attach cleanly.
    """
    if not notes:
        return []
    result: list[dict] = []
    cursor_tick = int(notes[0]["tick"])
    last_lang = "zh"
    for note in notes:
        tick = int(note["tick"])
        duration = max(1, int(note.get("duration", 1)))
        pitch = int(note["pitch"])
        if tick > cursor_tick:
            gap = tick - cursor_tick
            if gap < legato_gap_ticks and result and not result[-1]["is_rest"]:
                result[-1]["duration_ticks"] += gap
            else:
                result.append({
                    "lyric": "SP",
                    "syllable": "SP",
                    "lang": "rest",
                    "start_tick": cursor_tick,
                    "duration_ticks": gap,
                    "midi_pitch": pitch,
                    "is_rest": True,
                    "is_sustain": False,
                })
        vocal = note.get("vocal") or {}
        lyric = str(vocal.get("lyric") or "").strip()
        explicit_pinyin = str(vocal.get("pinyin") or "").strip()
        if lyric in {"-", "ー"}:
            result.append({
                "lyric": lyric,
                "syllable": "-",
                "lang": last_lang,
                "start_tick": tick,
                "duration_ticks": duration,
                "midi_pitch": pitch,
                "is_rest": False,
                "is_sustain": True,
            })
        else:
            if explicit_pinyin:
                lang = "zh"
                cleaned = re.sub(r"([a-züê])[0-5](?![0-9])", r"\1", explicit_pinyin.lower())
                syllable = re.sub(r"[^a-zv]", "", cleaned.replace("ü", "v")) or "a"
            elif re.search(r"[\u3040-\u30ff]", lyric):
                lang = "ja"
                syllable = lyric
            elif any("\u3400" <= ch <= "\u9fff" or "\uf900" <= ch <= "\ufaff" for ch in lyric):
                lang = "zh"
                syllable = re.sub(r"[^a-zv]", "", "".join(lazy_pinyin(lyric, style=Style.NORMAL, v_to_u=False)).lower().replace("ü", "v")) or "a"
            elif re.search(r"[a-zA-Z]", lyric):
                lang = "en"
                syllable = re.sub(r"[^a-z]", "", lyric.lower()) or "a"
            else:
                lang = "zh"
                syllable = "a"
            last_lang = lang
            result.append({
                "lyric": lyric,
                "syllable": syllable,
                "lang": lang,
                "start_tick": tick,
                "duration_ticks": duration,
                "midi_pitch": pitch,
                "is_rest": False,
                "is_sustain": False,
            })
        cursor_tick = max(cursor_tick, tick + duration)
    return result


def compile_phrase_pitch_components(
    notes: list[dict],
    start_tick: int,
    end_tick: int,
    tempo: float,
    ppq: int = 480,
    sample_rate: int = 44100,
    hop_size: int = 512,
) -> tuple[list[float], list[float]]:
    """Sample a phrase into aligned (base_midi, tuning_delta_semitones) frame arrays."""
    if not notes:
        return [], []
    seconds_per_tick = 60.0 / max(20.0, float(tempo)) / max(1, int(ppq))
    total_sec = max(0.05, (end_tick - start_tick) * seconds_per_tick)
    frame_sec = max(1, int(hop_size)) / max(8000, int(sample_rate))
    num_frames = max(1, int(math.ceil(total_sec / frame_sec)))
    base_midi: list[float] = []
    deltas: list[float] = []

    for i in range(num_frames):
        t_sec = i * frame_sec
        t_tick = start_tick + t_sec / seconds_per_tick
        active = None
        for note in notes:
            n_start = int(note["tick"])
            n_end = n_start + max(1, int(note.get("duration", 1)))
            if n_start <= t_tick < n_end:
                active = note
                break
        if active is None:
            active = min(
                notes,
                key=lambda n: min(abs(int(n["tick"]) - t_tick), abs(int(n["tick"]) + int(n.get("duration", 1)) - t_tick)),
            )

        vocal = active.get("vocal") or {}
        note_dur_sec = max(0.05, max(1, int(active.get("duration", 1))) * seconds_per_tick)
        local_sec = max(0.0, min(note_dur_sec, (t_tick - int(active["tick"])) * seconds_per_tick))
        glide = min(0.12, note_dur_sec / 3.0)

        cents = float(vocal.get("cents", 0.0))
        glide_in = float(vocal.get("glide_in", 0.0)) * max(0.0, 1.0 - local_sec / glide)
        glide_out = float(vocal.get("glide_out", 0.0)) * max(0.0, 1.0 - (note_dur_sec - local_sec) / glide)
        vib_ramp = min(1.0, max(0.0, (local_sec - glide) / 0.08))
        vibrato = (
            float(vocal.get("vibrato_depth", 0.0))
            * math.sin(2.0 * math.pi * float(vocal.get("vibrato_rate", 5.0)) * local_sec)
            * vib_ramp
        )
        env = _envelope_at(vocal.get("pitch_envelope"), local_sec / note_dur_sec)
        total_cents = max(-1200.0, min(1200.0, cents + glide_in + glide_out + vibrato + env))
        base_midi.append(float(int(active["pitch"])))
        deltas.append(round(total_cents / 100.0, 4))

    return base_midi, deltas


def compile_phrase_f0(
    notes: list[dict],
    start_tick: int,
    end_tick: int,
    tempo: float,
    ppq: int = 480,
    sample_rate: int = 44100,
    hop_size: int = 512,
) -> list[float]:
    """Sample a vocal phrase's notes and vocal tuning parameters into a continuous frame-level F0 (Hz) curve."""
    base_midi, deltas = compile_phrase_pitch_components(
        notes, start_tick, end_tick, tempo, ppq=ppq, sample_rate=sample_rate, hop_size=hop_size
    )
    return [round(440.0 * (2.0 ** ((m + d - 69.0) / 12.0)), 3) for m, d in zip(base_midi, deltas)]


def compile_vocal_phrase(phrase: dict, bank_manifest: dict, tempo: float, ppq: int = 480) -> dict:
    """Compile a single segmented vocal phrase into DiffSinger inference payload."""
    sample_rate = int(bank_manifest.get("sample_rate", 44100))
    hop_size = int(bank_manifest.get("hop_size", 512))
    phonemes = compile_phrase_phonemes(phrase["notes"])
    words = compile_phrase_words(phrase["notes"])
    base_midi, tuning_delta = compile_phrase_pitch_components(
        phrase["notes"],
        phrase["start_tick"],
        phrase["end_tick"],
        tempo,
        ppq=ppq,
        sample_rate=sample_rate,
        hop_size=hop_size,
    )
    f0 = [round(440.0 * (2.0 ** ((m + d - 69.0) / 12.0)), 3) for m, d in zip(base_midi, tuning_delta)]
    return {
        "phrase_id": phrase["id"],
        "hash": phrase["hash"],
        "bank_id": bank_manifest.get("id"),
        "sample_rate": sample_rate,
        "hop_size": hop_size,
        "tempo": float(tempo),
        "ppq": int(ppq),
        "start_tick": phrase["start_tick"],
        "end_tick": phrase["end_tick"],
        "words": words,
        "phonemes": phonemes,
        "base_midi": base_midi,
        "tuning_delta_semitones": tuning_delta,
        "f0": f0,
    }
