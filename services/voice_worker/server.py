"""Local HTTP inference sidecar for OpenUtau DiffSinger ONNX vocal synthesis."""

from __future__ import annotations

import argparse
import gc
import io
import json
import math
import sys
import threading
import time
import traceback
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np
import onnxruntime as ort
from scipy import signal
import yaml

MAX_BODY_BYTES = 16 * 1024 * 1024
SP_TOKENS = {"SP", "AP", "sil", "pau", "br"}
VOICELESS_STOPS = {"p", "t", "k"}
FRICATIVE_CONSONANTS = {"ch", "sh", "zh", "f", "s", "c", "q", "x", "h", "j", "z"}
ASPIRATED_CONSONANTS = VOICELESS_STOPS | FRICATIVE_CONSONANTS
VOICED_PLOSIVES = {"b", "d", "g"}
STOP_CLOSURE_TOKENS = VOICED_PLOSIVES | {"cl", "vf"}
NASAL_CONSONANTS = {"m", "n"}
ORAL_SONORANTS = {"l", "r", "y", "w"}
VOICED_SONORANTS = NASAL_CONSONANTS | ORAL_SONORANTS
OTHER_CONSONANTS = VOICED_PLOSIVES | VOICED_SONORANTS | {"cl", "vf", "hh", "wh"}
CODA_NASALS = {"N", "ng", "n"}


def _base_phoneme_name(ph: str) -> str:
    return ph.split("/", 1)[1] if "/" in ph else ph


def _is_consonant_phoneme(ph: str) -> bool:
    if ph in SP_TOKENS:
        return False
    base = _base_phoneme_name(ph)
    return base in ASPIRATED_CONSONANTS or base in OTHER_CONSONANTS


def _refine_consonant_durations(
    phonemes: list[str],
    ph_dur_list: list[int],
    word_div: list[int],
) -> list[int]:
    """Ensure vowel nuclei (韵腹) have ample duration—especially on short notes—while keeping onsets crisp."""
    durs = [int(x) for x in ph_dur_list]
    cursor = 0
    for cnt in word_div:
        cnt = max(1, int(cnt))
        if cnt >= 2 and cursor + cnt <= len(durs):
            word_slice = phonemes[cursor : cursor + cnt]
            word_total = sum(durs[cursor : cursor + cnt])
            is_short = word_total <= 24

            # Locate main vowel nucleus (prefer non-consonant, non-coda).
            vowel_idx = cursor
            for j in range(cursor, cursor + cnt):
                b = _base_phoneme_name(phonemes[j])
                if not _is_consonant_phoneme(phonemes[j]) and b not in CODA_NASALS:
                    vowel_idx = j
                    break

            # 1. Cap consonant onset cleanly without starving the vowel or pinching stop/nasal closures.
            first_ph = word_slice[0]
            if _is_consonant_phoneme(first_ph) and vowel_idx != cursor:
                base = _base_phoneme_name(first_ph)
                is_voiceless_stop = base in VOICELESS_STOPS
                is_fric_or_asp = base in FRICATIVE_CONSONANTS
                is_closed_onset = base in (VOICED_PLOSIVES | NASAL_CONSONANTS)
                if is_short:
                    if is_voiceless_stop:
                        max_abs, min_floor, ratio = 7, 4, 0.28
                    elif is_fric_or_asp:
                        max_abs, min_floor, ratio = 6, 4, 0.28
                    elif is_closed_onset:
                        max_abs, min_floor, ratio = 6, 4, 0.25
                    else:
                        max_abs, min_floor, ratio = 5, 3, 0.22
                else:
                    if is_voiceless_stop:
                        max_abs, min_floor, ratio = 9, 5, 0.30
                    elif is_fric_or_asp:
                        max_abs, min_floor, ratio = 8, 4, 0.30
                    elif is_closed_onset:
                        max_abs, min_floor, ratio = 8, 5, 0.26
                    else:
                        max_abs, min_floor, ratio = 6, 3, 0.24
                cap = min(max_abs, max(min_floor, int(round(word_total * ratio))))
                if durs[cursor] > cap:
                    excess = durs[cursor] - cap
                    durs[cursor] = cap
                    durs[vowel_idx] += excess

            # 2. Balance trailing codas: preserve enough frames for -n/-ng nasal closure while keeping nucleus full.
            for j in range(vowel_idx + 1, cursor + cnt):
                b = _base_phoneme_name(phonemes[j])
                if b == "ng":
                    coda_min = 4 if word_total >= 14 else 3
                    coda_cap = (
                        min(6, max(coda_min, int(round(word_total * 0.24))))
                        if is_short
                        else min(14, max(6, int(round(word_total * 0.24))))
                    )
                    if durs[j] < coda_min and durs[vowel_idx] - (coda_min - durs[j]) >= 7:
                        need = coda_min - durs[j]
                        durs[j] += need
                        durs[vowel_idx] -= need
                elif b in CODA_NASALS:
                    coda_min = 4 if word_total >= 14 else 3
                    coda_cap = (
                        min(5, max(coda_min, int(round(word_total * 0.22))))
                        if is_short
                        else min(12, max(5, int(round(word_total * 0.20))))
                    )
                    if durs[j] < coda_min and durs[vowel_idx] - (coda_min - durs[j]) >= 7:
                        need = coda_min - durs[j]
                        durs[j] += need
                        durs[vowel_idx] -= need
                else:
                    # Compound vowel glide tail (e.g. U/I in xiao/ai): keep enough for glide without starving nucleus.
                    coda_cap = (
                        min(5, max(3, int(round(word_total * 0.24))))
                        if is_short
                        else min(12, max(4, int(round(word_total * 0.32))))
                    )
                if durs[j] > coda_cap:
                    excess = durs[j] - coda_cap
                    durs[j] = coda_cap
                    durs[vowel_idx] += excess
        cursor += cnt
    return durs


def _shape_variance_contours(
    phonemes: list[str],
    ph_dur_list: list[int],
    variance_preds: dict[str, np.ndarray],
) -> tuple[np.ndarray, np.ndarray]:
    """Shape breathiness and tension contours with tight stop/nasal closures and clean boundary preservation."""
    n_frames = sum(int(d) for d in ph_dur_list)
    is_sp_frame = np.zeros(n_frames, dtype=bool)
    is_voiceless_stop_hold = np.zeros(n_frames, dtype=bool)
    is_voiceless_stop_burst = np.zeros(n_frames, dtype=bool)
    is_fricative_cons = np.zeros(n_frames, dtype=bool)
    is_plosive_cons = np.zeros(n_frames, dtype=bool)
    is_closed_nasal = np.zeros(n_frames, dtype=bool)
    is_oral_sonorant = np.zeros(n_frames, dtype=bool)

    f_cursor = 0
    for ph, d in zip(phonemes, ph_dur_list):
        dur = max(0, int(d))
        if dur == 0:
            continue
        if ph in SP_TOKENS:
            is_sp_frame[f_cursor : f_cursor + dur] = True
        else:
            base = _base_phoneme_name(ph)
            if base in VOICELESS_STOPS:
                if dur >= 2:
                    hold = max(1, (dur * 2) // 3)
                    is_voiceless_stop_hold[f_cursor : f_cursor + hold] = True
                    is_voiceless_stop_burst[f_cursor + hold : f_cursor + dur] = True
                else:
                    is_voiceless_stop_burst[f_cursor : f_cursor + dur] = True
            elif base in FRICATIVE_CONSONANTS:
                is_fricative_cons[f_cursor : f_cursor + dur] = True
            elif base in STOP_CLOSURE_TOKENS:
                is_plosive_cons[f_cursor : f_cursor + dur] = True
            elif base in (NASAL_CONSONANTS | CODA_NASALS):
                is_closed_nasal[f_cursor : f_cursor + dur] = True
            elif base in ORAL_SONORANTS:
                is_oral_sonorant[f_cursor : f_cursor + dur] = True
        f_cursor += dur

    sp_mask = is_sp_frame[None, :]
    stop_hold_mask = is_voiceless_stop_hold[None, :]
    stop_burst_mask = is_voiceless_stop_burst[None, :]
    fric_mask = is_fricative_cons[None, :]
    plo_mask = is_plosive_cons[None, :]
    nasal_mask = is_closed_nasal[None, :]
    oral_son_mask = is_oral_sonorant[None, :]
    tight_closure_mask = plo_mask | stop_hold_mask | nasal_mask

    if "breathiness" in variance_preds:
        raw_bre = np.asarray(variance_preds["breathiness"], dtype=np.float32).reshape(1, n_frames)
        active_vowel_mask = ~(sp_mask | stop_hold_mask | stop_burst_mask | fric_mask | plo_mask | nasal_mask | oral_son_mask)
        vowel_vals = raw_bre[active_vowel_mask]
        vowel_median = float(np.median(vowel_vals)) if vowel_vals.size > 0 else float(np.median(raw_bre))
        if vowel_median < -5.0:
            # Standard DiffSinger dB breathiness scale (typically -80..-8 dB): adapt suppression to bank baseline.
            vowel_shift = max(8.0, min(18.0, vowel_median + 42.0))
            vowel_bre = np.minimum(np.clip(raw_bre - vowel_shift, -72.0, -30.0), -38.0)
            fric_bre = np.clip(raw_bre, -40.0, -8.0)
            burst_bre = np.clip(raw_bre - 4.0, -45.0, -10.0)
            plo_bre = np.clip(raw_bre - 26.0, -78.0, -60.0)
            nasal_bre = np.minimum(np.clip(raw_bre - 18.0, -76.0, -46.0), -56.0)
            oral_son_bre = np.minimum(np.clip(raw_bre - 12.0, -68.0, -30.0), -36.0)
            sp_bre = -85.0
            hold_bre = -68.0
        else:
            # Non-dB / linear-scale breathiness fallback: gently attenuate without slamming out of range.
            vowel_bre = np.clip(raw_bre * 0.45, -1.0, 1.0)
            fric_bre = np.clip(raw_bre, -1.0, 1.0)
            burst_bre = np.clip(raw_bre * 0.85, -1.0, 1.0)
            plo_bre = np.clip(raw_bre * 0.1, -1.0, 0.05)
            nasal_bre = np.clip(raw_bre * 0.15, -1.0, 0.08)
            oral_son_bre = np.clip(raw_bre * 0.5, -1.0, 1.0)
            sp_bre = 0.0
            hold_bre = 0.0
        breathiness = np.where(
            sp_mask,
            sp_bre,
            np.where(
                stop_hold_mask,
                hold_bre,
                np.where(
                    plo_mask,
                    plo_bre,
                    np.where(
                        nasal_mask,
                        nasal_bre,
                        np.where(
                            stop_burst_mask,
                            burst_bre,
                            np.where(fric_mask, fric_bre, np.where(oral_son_mask, oral_son_bre, vowel_bre)),
                        ),
                    ),
                ),
            ),
        ).astype(np.float32)
    else:
        breathiness = np.where(
            sp_mask,
            -90.0,
            np.where(
                stop_hold_mask | plo_mask,
                -65.0,
                np.where(
                    nasal_mask,
                    -58.0,
                    np.where(fric_mask | stop_burst_mask, -18.0, -45.0),
                ),
            ),
        ).astype(np.float32)

    raw_ten = np.asarray(
        variance_preds.get("tension", np.zeros((1, n_frames), dtype=np.float32)),
        dtype=np.float32,
    ).reshape(1, n_frames)
    tension = np.where(
        sp_mask,
        0.0,
        np.where(
            plo_mask,
            np.clip(raw_ten + 1.2, 0.8, 3.8),
            np.where(
                stop_hold_mask,
                np.clip(raw_ten + 1.2, 0.8, 3.5),
                np.where(
                    stop_burst_mask,
                    np.clip(raw_ten + 0.2, 0.0, 2.5),
                    np.where(
                        nasal_mask,
                        np.clip(raw_ten * 0.4, 0.0, 0.65),
                        np.where(fric_mask, np.clip(raw_ten, -0.5, 2.5), np.clip(raw_ten + 0.6, 0.2, 4.0)),
                    ),
                ),
            ),
        ),
    ).astype(np.float32)

    # Smooth only non-closure frames so vowel breathiness/tension never smears across tight stop/nasal boundaries.
    if n_frames >= 5:
        k = np.asarray([0.25, 0.5, 0.25], dtype=np.float32)
        keep_raw = sp_mask | tight_closure_mask
        sm_b = np.convolve(np.pad(breathiness[0], (1, 1), mode="edge"), k, mode="valid")[None, :]
        sm_t = np.convolve(np.pad(tension[0], (1, 1), mode="edge"), k, mode="valid")[None, :]
        breathiness = np.where(keep_raw, breathiness, sm_b).astype(np.float32)
        tension = np.where(keep_raw, tension, sm_t).astype(np.float32)

    return breathiness, tension


def _apply_vocal_cleanup(audio: np.ndarray, sample_rate: int) -> np.ndarray:
    out = np.asarray(audio, dtype=np.float32).reshape(-1)
    if out.size == 0:
        return out
    out = out - float(np.mean(out))
    if out.size > 64 and sample_rate > 400:
        sos = signal.butter(2, 75.0 / (sample_rate / 2.0), btype="highpass", output="sos")
        out = signal.sosfiltfilt(sos, out).astype(np.float32)
    fade = min(int(sample_rate * 0.005), out.size // 4)
    if fade > 0:
        out[:fade] *= np.linspace(0.0, 1.0, fade, dtype=np.float32)
        out[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)
    peak = float(np.max(np.abs(out)))
    if peak > 0.95:
        out = out * (0.95 / peak)
    return out


def _pcm_to_wav_bytes(audio: np.ndarray, sample_rate: int) -> bytes:
    clipped = np.clip(audio, -1.0, 1.0)
    pcm16 = (clipped * 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


def _parse_dsdict_entries(path: Path) -> dict[str, list[str]]:
    """Parse OpenUtau dsdict YAML entries quickly without building huge YAML ASTs."""
    out: dict[str, list[str]] = {}
    in_entries = False
    in_phonemes = False
    cur_grapheme: str | None = None
    cur_phonemes: list[str] = []
    fallback = False

    def _strip_quotes(val: str) -> str:
        val = val.strip()
        if len(val) >= 2 and ((val[0] == val[-1] == "'") or (val[0] == val[-1] == '"')):
            return val[1:-1]
        return val

    def _flush() -> None:
        if cur_grapheme and cur_phonemes:
            g = cur_grapheme.strip()
            if g:
                out.setdefault(g, list(cur_phonemes))
                out.setdefault(g.lower(), list(cur_phonemes))

    with path.open("r", encoding="utf-8-sig", errors="replace") as f:
        for raw_line in f:
            line = raw_line.rstrip("\r\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if not in_entries:
                if line.strip() == "entries:":
                    in_entries = True
                elif line.startswith("entries:"):
                    fallback = True
                    break
                continue
            if not line.startswith(" ") and not line.startswith("-"):
                break
            stripped = line.lstrip()
            if line.startswith("- grapheme:") or stripped.startswith("- grapheme:"):
                _flush()
                cur_grapheme = _strip_quotes(line.split("grapheme:", 1)[1])
                cur_phonemes = []
                in_phonemes = False
            elif stripped.startswith("phonemes:"):
                rest = stripped.split("phonemes:", 1)[1].strip()
                if rest.startswith("[") and rest.endswith("]"):
                    cur_phonemes = [_strip_quotes(p) for p in rest[1:-1].split(",") if _strip_quotes(p)]
                    in_phonemes = False
                elif not rest:
                    in_phonemes = True
                else:
                    fallback = True
                    break
            elif in_phonemes and stripped.startswith("- "):
                ph = _strip_quotes(stripped[2:])
                if ph:
                    cur_phonemes.append(ph)
            elif cur_grapheme is not None and (stripped.startswith("type:") or stripped.startswith("symbol:")):
                continue
            else:
                fallback = True
                break
    _flush()

    if not fallback and (out or in_entries):
        return out

    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    raw = yaml.load(path.read_text(encoding="utf-8-sig"), Loader=loader)
    if not isinstance(raw, dict):
        return {}
    out = {}
    entries = raw.get("entries")
    if isinstance(entries, list):
        for item in entries:
            if not isinstance(item, dict):
                continue
            grapheme = item.get("grapheme")
            phonemes = item.get("phonemes")
            if isinstance(grapheme, str) and isinstance(phonemes, list) and phonemes:
                out.setdefault(grapheme.strip(), [str(p) for p in phonemes if p])
                out.setdefault(grapheme.strip().lower(), [str(p) for p in phonemes if p])
    elif isinstance(entries, dict):
        for k, v in entries.items():
            if isinstance(v, list) and v:
                out[str(k).strip().lower()] = [str(p) for p in v if p]
    return out


def _parse_txt_dictionary(path: Path) -> dict[str, list[str]]:
    """Parse OpenUtau TSV/whitespace phoneme dictionary (.txt) into grapheme -> phoneme list."""
    out: dict[str, list[str]] = {}
    with path.open("r", encoding="utf-8-sig", errors="replace") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if "\t" in line:
                left, _, right = line.partition("\t")
            else:
                parts = line.split(None, 1)
                if len(parts) < 2:
                    continue
                left, right = parts[0], parts[1]
            grapheme = left.strip()
            phonemes = [p.strip() for p in right.replace(",", " ").split() if p.strip()]
            if grapheme and phonemes:
                out.setdefault(grapheme, phonemes)
                out.setdefault(grapheme.lower(), phonemes)
    return out


def _resolve_silence_token(ph_map: dict[str, int]) -> str:
    for cand in ("SP", "sil", "pau", "sp", "AP"):
        if cand in ph_map:
            return cand
    return next(iter(ph_map), "SP")


def _allocate_fallback_durs(word_div: list[int], word_dur: list[int]) -> list[int]:
    """Allocate fallback frame durations per phoneme ensuring exact sum per word."""
    flat: list[int] = []
    for cnt, target_f in zip(word_div, word_dur):
        cnt = max(1, int(cnt))
        target = max(cnt, int(target_f))
        if cnt == 1:
            seg = [target]
        elif cnt == 2:
            onset = max(1, min(target - 1, int(round(target * 0.25))))
            seg = [onset, target - onset]
        else:
            onset = max(1, int(round(target * 0.20)))
            coda = max(1, int(round(target * 0.18)))
            middle_count = cnt - 2
            rem = target - onset - coda
            if rem < middle_count:
                onset = max(1, target - middle_count - 1)
                coda = max(1, target - middle_count - onset)
                rem = max(middle_count, target - onset - coda)
            mid_each = rem // middle_count
            mids = [mid_each] * middle_count
            mids[0] += rem - sum(mids)
            seg = [onset, *mids, coda]
        flat.extend(seg)
    return flat


def _scale_predicted_durs(raw_durs: np.ndarray, word_div: list[int], word_dur: list[int]) -> list[int]:
    """Scale dur.onnx predictions proportionally per word so each word sums exactly to word_dur."""
    flat: list[int] = []
    cursor = 0
    raw_flat = np.asarray(raw_durs, dtype=np.float64).reshape(-1)
    for cnt, target_f in zip(word_div, word_dur):
        cnt = max(1, int(cnt))
        target = max(cnt, int(target_f))
        seg = raw_flat[cursor : cursor + cnt]
        cursor += cnt
        if seg.size != cnt or not np.all(np.isfinite(seg)):
            flat.extend(_allocate_fallback_durs([cnt], [target]))
            continue
        seg = np.maximum(0.1, seg)
        scaled = np.maximum(1, np.round(seg * (target / float(seg.sum()))).astype(np.int64))
        diff = int(target - int(scaled.sum()))
        if diff > 0:
            scaled[int(np.argmax(seg))] += diff
        elif diff < 0:
            to_sub = -diff
            order = np.argsort(-scaled)
            for idx in order:
                if to_sub <= 0:
                    break
                take = min(to_sub, int(scaled[idx]) - 1)
                if take > 0:
                    scaled[idx] -= take
                    to_sub -= take
        flat.extend(int(v) for v in scaled.tolist())
    return flat


def _resolve_word_phonemes(
    syllable: str,
    lang: str,
    ph_map: dict[str, int],
    dsdicts: dict[str, dict[str, list[str]]],
) -> list[str]:
    candidates: list[list[str]] = []
    for bucket in (dsdicts.get(lang, {}), dsdicts.get("default", {})):
        if syllable in bucket:
            candidates.append(bucket[syllable])
        elif syllable.lower() in bucket:
            candidates.append(bucket[syllable.lower()])
    candidates.extend([
        [f"{lang}/{syllable}"],
        [syllable],
        [f"zh/{syllable.lower()}"],
        [syllable.lower()],
        ["zh/a"],
        ["a"],
    ])
    for seq in candidates:
        valid = [p for p in seq if p in ph_map and p not in SP_TOKENS]
        if valid:
            return valid
    sil = _resolve_silence_token(ph_map)
    return [sil]


def _build_word_sequence(
    words: list[dict],
    sec_per_tick: float,
    frame_sec: float,
    ph_map: dict[str, int],
    ph_var_map: dict[str, int],
    lang_map: dict[str, int],
    dsdicts: dict[str, dict[str, list[str]]],
    pad_frames: int = 12,
) -> dict:
    """Convert phrase word/rest/sustain records into padded DiffSinger token and timing arrays."""
    valid_midis = [int(w["midi_pitch"]) for w in words if not w.get("is_rest") and int(w.get("midi_pitch") or 0) > 0]
    first_midi = valid_midis[0] if valid_midis else 60
    last_midi = valid_midis[-1] if valid_midis else 60
    sil_tok = _resolve_silence_token(ph_map)

    phonemes: list[str] = [sil_tok]
    token_langs: list[int] = [0]
    word_div: list[int] = [1]
    word_dur: list[int] = [pad_frames]
    ph_midi: list[int] = [0]
    note_midi: list[float] = [float(first_midi)]
    note_dur: list[int] = [pad_frames]
    note_rest: list[bool] = [True]
    last_valid_midi = first_midi
    has_active_word = False

    def _lang_for_ph(ph: str, word_lang: str) -> int:
        if ph in SP_TOKENS:
            return 0
        if "/" in ph:
            prefix = ph.split("/", 1)[0]
            if prefix in lang_map:
                return int(lang_map[prefix])
        return int(lang_map.get(word_lang, 0))

    for word in words:
        dur_ticks = max(1, int(word.get("duration_ticks") or 1))
        frames = max(1, int(round(dur_ticks * sec_per_tick / frame_sec)))
        is_rest = bool(word.get("is_rest"))
        is_sustain = bool(word.get("is_sustain"))
        midi = int(word.get("midi_pitch") or last_valid_midi)

        if is_rest:
            if phonemes[-1] in SP_TOKENS:
                word_dur[-1] += frames
                note_dur[-1] += frames
            else:
                phonemes.append(sil_tok)
                token_langs.append(0)
                word_div.append(1)
                word_dur.append(frames)
                ph_midi.append(0)
                note_midi.append(float(last_valid_midi))
                note_dur.append(frames)
                note_rest.append(True)
            continue

        last_valid_midi = midi
        if is_sustain and has_active_word and phonemes[-1] not in SP_TOKENS:
            word_dur[-1] += frames
            note_midi.append(float(midi))
            note_dur.append(frames)
            note_rest.append(False)
            continue

        lang = str(word.get("lang") or "zh")
        syll = str(word.get("syllable") or "a").strip()
        resolved = _resolve_word_phonemes(syll, lang, ph_map, dsdicts)
        # Prevent nasal coda (N/ng) -> oral lateral/liquid (l/r/y/w) coarticulation (e.g. 潺流 -> 潺牛)
        # by inserting a 2-frame (~23ms) velum-reset SP borrowed from the preceding word's duration.
        if (
            has_active_word
            and phonemes[-1] not in SP_TOKENS
            and _base_phoneme_name(phonemes[-1]) in CODA_NASALS
            and resolved
            and _base_phoneme_name(resolved[0]) in ORAL_SONORANTS
            and word_dur[-1] >= word_div[-1] + 4
        ):
            reset_frames = 2
            word_dur[-1] -= reset_frames
            phonemes.append(sil_tok)
            token_langs.append(0)
            word_div.append(1)
            word_dur.append(reset_frames)
            ph_midi.append(0)
            if note_dur and note_dur[-1] > reset_frames + 2:
                note_dur[-1] -= reset_frames
                note_midi.append(float(last_valid_midi))
                note_dur.append(reset_frames)
                note_rest.append(True)
        target_frames = max(len(resolved), frames)
        if target_frames > frames:
            frames = target_frames
        phonemes.extend(resolved)
        token_langs.extend(_lang_for_ph(p, lang) for p in resolved)
        word_div.append(len(resolved))
        word_dur.append(frames)
        ph_midi.extend([0 if p in SP_TOKENS else midi for p in resolved])
        note_midi.append(float(midi))
        note_dur.append(frames)
        note_rest.append(False)
        has_active_word = True

    if phonemes[-1] in SP_TOKENS:
        word_dur[-1] += pad_frames
        note_dur[-1] += pad_frames
    else:
        phonemes.append(sil_tok)
        token_langs.append(0)
        word_div.append(1)
        word_dur.append(pad_frames)
        ph_midi.append(0)
        note_midi.append(float(last_midi))
        note_dur.append(pad_frames)
        note_rest.append(True)

    sp_id = int(ph_map.get(sil_tok, 0))
    tokens_ac = [int(ph_map.get(p, sp_id)) for p in phonemes]
    tokens_var = [int(ph_var_map.get(p, ph_map.get(p, sp_id))) for p in phonemes]
    return {
        "phonemes": phonemes,
        "tokens_ac": tokens_ac,
        "tokens_var": tokens_var,
        "languages": token_langs,
        "word_div": word_div,
        "word_dur": word_dur,
        "ph_midi": ph_midi,
        "note_midi": note_midi,
        "note_dur": note_dur,
        "note_rest": note_rest,
        "pad_frames": pad_frames,
    }


def _resize_1d_edge(values: np.ndarray, target_len: int) -> np.ndarray:
    arr = np.asarray(values, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return np.zeros(target_len, dtype=np.float32)
    if arr.size == target_len:
        return arr.copy()
    if arr.size == 1:
        return np.full(target_len, float(arr[0]), dtype=np.float32)
    x_old = np.linspace(0.0, 1.0, arr.size)
    x_new = np.linspace(0.0, 1.0, target_len)
    return np.interp(x_new, x_old, arr).astype(np.float32)


class VoiceWorkerEngine:
    """Thread-safe ONNX Runtime DiffSinger engine with idle VRAM unload and CPU fallback."""

    def __init__(self, device: str = "auto", idle_unload_seconds: float = 90.0) -> None:
        self.device = device
        self.idle_unload_seconds = max(10.0, float(idle_unload_seconds))
        self._lock = threading.Lock()
        self.active_provider: str | None = None
        self.loaded_bank_id: str | None = None
        self.last_used: float = time.monotonic()
        self.sessions: dict[str, ort.InferenceSession] = {}
        self._asset_cache: dict[str, dict] = {}

    def status(self) -> dict:
        with self._lock:
            idle_seconds = max(0.0, time.monotonic() - self.last_used)
            return {
                "loaded_bank_id": self.loaded_bank_id,
                "provider": self.active_provider or "idle",
                "idle_seconds": round(idle_seconds, 2),
                "idle_unload_seconds": self.idle_unload_seconds,
            }

    def unload(self) -> None:
        with self._lock:
            self.sessions.clear()
            self._asset_cache.clear()
            gc.collect()
            self.loaded_bank_id = None
            self.active_provider = None

    def maybe_unload_idle(self) -> bool:
        with self._lock:
            if not self.sessions:
                return False
            if time.monotonic() - self.last_used < self.idle_unload_seconds:
                return False
            self.sessions.clear()
            self._asset_cache.clear()
            gc.collect()
            self.loaded_bank_id = None
            self.active_provider = None
            return True

    def _create_session(self, model_path: Path) -> tuple[ort.InferenceSession, str]:
        opts = ort.SessionOptions()
        available = set(ort.get_available_providers())
        want_cuda = self.device in ("auto", "cuda") and "CUDAExecutionProvider" in available
        if want_cuda:
            try:
                sess = ort.InferenceSession(
                    str(model_path),
                    providers=["CUDAExecutionProvider", "CPUExecutionProvider"],
                    sess_options=opts,
                )
                active = "cuda" if "CUDAExecutionProvider" in sess.get_providers() else "cpu"
                return sess, active
            except Exception:
                pass
        sess = ort.InferenceSession(str(model_path), providers=["CPUExecutionProvider"], sess_options=opts)
        return sess, "cpu"

    def _ensure_bank_loaded(self, bank_id: str, bank_dir: Path, payload: dict) -> None:
        if self.loaded_bank_id == bank_id and bank_id in self.sessions:
            return
        self.sessions.clear()
        self._asset_cache.clear()
        gc.collect()

        acoustic_rel = payload.get("acoustic")
        if not acoustic_rel:
            raise FileNotFoundError("缺少声学模型路径。")
        acoustic_path = (bank_dir / str(acoustic_rel)).resolve()
        if not acoustic_path.is_file():
            raise FileNotFoundError(f"找不到声学模型: {acoustic_rel}")
        acoustic_sess, provider = self._create_session(acoustic_path)
        self.sessions[bank_id] = acoustic_sess
        self.active_provider = provider

        optional_keys = {
            "vocoder": payload.get("vocoder"),
            "linguistic_dur": payload.get("linguistic_dur"),
            "dur": payload.get("dur_model"),
            "linguistic_pitch": payload.get("linguistic_pitch"),
            "pitch": payload.get("pitch_model"),
            "linguistic_variance": payload.get("linguistic_variance"),
            "variance": payload.get("variance_model"),
        }
        for key, rel in optional_keys.items():
            if not rel:
                continue
            model_path = (bank_dir / str(rel)).resolve()
            if model_path.is_file():
                sess, _ = self._create_session(model_path)
                self.sessions[f"{bank_id}_{key}"] = sess
        self.loaded_bank_id = bank_id

    def _load_bank_assets(self, bank_id: str, bank_dir: Path, payload: dict) -> dict:
        cached = self._asset_cache.get(bank_id)
        if cached is not None:
            return cached

        cfg_dir = str(payload.get("config_dir") or ".")
        assets: dict = {
            "phonemes": {},
            "phonemes_variance": {},
            "phonemes_dur": {},
            "phonemes_pitch": {},
            "languages": {},
            "dsdicts": {},
            "spk_embed": None,
        }

        ph_rel = payload.get("phonemes_path")
        if not ph_rel:
            cand = bank_dir / cfg_dir / "files" / "phonemes.json"
            if cand.is_file():
                ph_rel = cand.relative_to(bank_dir).as_posix()
        if ph_rel:
            ph_path = (bank_dir / str(ph_rel)).resolve()
            if ph_path.is_file():
                raw = json.loads(ph_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    assets["phonemes"] = {str(k): int(v) for k, v in raw.items()}

        ph_var_rel = payload.get("phonemes_variance_path")
        if ph_var_rel:
            pv_path = (bank_dir / str(ph_var_rel)).resolve()
            if pv_path.is_file():
                raw = json.loads(pv_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    assets["phonemes_variance"] = {str(k): int(v) for k, v in raw.items()}
        if not assets["phonemes_variance"]:
            assets["phonemes_variance"] = dict(assets["phonemes"])

        for key, rel_key in (("phonemes_dur", "phonemes_dur_path"), ("phonemes_pitch", "phonemes_pitch_path")):
            rel = payload.get(rel_key)
            if rel:
                p_path = (bank_dir / str(rel)).resolve()
                if p_path.is_file():
                    raw = json.loads(p_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        assets[key] = {str(k): int(v) for k, v in raw.items()}
            if not assets[key]:
                assets[key] = dict(assets["phonemes_variance"])

        lang_rel = payload.get("languages_path")
        if not lang_rel:
            cand = bank_dir / cfg_dir / "files" / "languages.json"
            if cand.is_file():
                lang_rel = cand.relative_to(bank_dir).as_posix()
        if lang_rel:
            lang_path = (bank_dir / str(lang_rel)).resolve()
            if lang_path.is_file():
                raw = json.loads(lang_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    assets["languages"] = {str(k): int(v) for k, v in raw.items()}

        dsdicts_meta = payload.get("dsdicts") or {}
        if isinstance(dsdicts_meta, dict):
            for lang, rel in dsdicts_meta.items():
                if not rel:
                    continue
                dpath = (bank_dir / str(rel)).resolve()
                if dpath.is_file():
                    try:
                        parsed = _parse_dsdict_entries(dpath)
                        if parsed:
                            assets["dsdicts"][str(lang).lower()] = parsed
                    except Exception as exc:
                        print(f"[voice_worker] 读取词典 {rel} 失败: {exc}", file=sys.stderr, flush=True)

        txt_dicts_meta = payload.get("txt_dicts") or {}
        if not txt_dicts_meta and payload.get("zh_dict_path"):
            txt_dicts_meta = {"zh": payload["zh_dict_path"]}
        if isinstance(txt_dicts_meta, dict):
            for lang, rel in txt_dicts_meta.items():
                if not rel:
                    continue
                tpath = (bank_dir / str(rel)).resolve()
                if tpath.is_file():
                    try:
                        parsed = _parse_txt_dictionary(tpath)
                        if parsed:
                            bucket = assets["dsdicts"].setdefault(str(lang).lower(), {})
                            for k, v in parsed.items():
                                bucket.setdefault(k, v)
                    except Exception as exc:
                        print(f"[voice_worker] 读取 txt 词典 {rel} 失败: {exc}", file=sys.stderr, flush=True)

        hidden_size = int(payload.get("hidden_size") or 256)
        spk_embeds: dict[str, np.ndarray] = {}
        for spk in payload.get("speakers") or []:
            spk_str = str(spk).strip()
            if not spk_str:
                continue
            for base in (bank_dir / cfg_dir, bank_dir):
                for suffix in (".emb", ""):
                    emb_path = (base / f"{spk_str}{suffix}").resolve()
                    if emb_path.is_file() and emb_path.is_relative_to(bank_dir.resolve()):
                        vec = np.fromfile(emb_path, dtype=np.float32)
                        if vec.size >= hidden_size:
                            spk_embeds[spk_str] = vec[:hidden_size]
                            spk_embeds.setdefault(Path(spk_str).name, vec[:hidden_size])
                            break
                if spk_str in spk_embeds:
                    break
        assets["spk_embeds"] = spk_embeds
        if spk_embeds:
            assets["spk_embed"] = next(iter(spk_embeds.values()))
        else:
            if payload.get("speakers"):
                print(
                    f"[voice_worker] 警告：声库 {bank_id} 缺少说话人向量 (.emb)，将使用零向量兜底，建议重新导入完整 ZIP。",
                    file=sys.stderr,
                    flush=True,
                )
            assets["spk_embed"] = np.zeros(hidden_size, dtype=np.float32)

        self._asset_cache[bank_id] = assets
        return assets

    def synthesize(self, payload: dict) -> bytes:
        bank_id = str(payload.get("bank_id") or "")
        bank_dir_raw = payload.get("bank_dir")
        acoustic_rel = payload.get("acoustic")
        sample_rate = int(payload.get("sample_rate") or 44100)
        hop_size = int(payload.get("hop_size") or 512)

        with self._lock:
            self.last_used = time.monotonic()
            if not acoustic_rel:
                audio = self._synthesize_formant_fallback(payload, sample_rate, hop_size)
                return _pcm_to_wav_bytes(audio, sample_rate)
            if not bank_id or not bank_dir_raw:
                raise ValueError("缺少声库 ID 或目录路径。")
            try:
                bank_dir = Path(str(bank_dir_raw)).resolve()
                self._ensure_bank_loaded(bank_id, bank_dir, payload)
                acoustic = self.sessions.get(bank_id)
                vocoder = self.sessions.get(f"{bank_id}_vocoder")
                if acoustic is None or vocoder is None:
                    raise RuntimeError("DiffSinger 声库缺少 acoustic 或 vocoder ONNX 模型。")
                assets = self._load_bank_assets(bank_id, bank_dir, payload)
                audio = self._run_onnx_pipeline(bank_id, acoustic, vocoder, assets, payload)
                return _pcm_to_wav_bytes(audio, sample_rate)
            except Exception as exc:
                traceback.print_exc(file=sys.stderr)
                raise RuntimeError(f"DiffSinger 推理异常: {exc}") from exc

    def _words_from_payload(self, payload: dict) -> list[dict]:
        words = payload.get("words")
        if isinstance(words, list) and words:
            return words
        raw_phonemes = payload.get("phonemes") or [{"phoneme": "a", "duration_ticks": 480, "midi_pitch": 60, "is_rest": False}]
        converted: list[dict] = []
        for item in raw_phonemes:
            ph = str(item.get("phoneme") or "a")
            is_rest = bool(item.get("is_rest")) or ph in SP_TOKENS
            converted.append({
                "lyric": ph,
                "syllable": ph,
                "lang": "rest" if is_rest else "zh",
                "duration_ticks": max(1, int(item.get("duration_ticks") or 1)),
                "midi_pitch": int(item.get("midi_pitch") or 60),
                "is_rest": is_rest,
                "is_sustain": False,
            })
        return converted

    def _run_onnx_pipeline(
        self,
        bank_id: str,
        acoustic: ort.InferenceSession,
        vocoder: ort.InferenceSession,
        assets: dict,
        payload: dict,
    ) -> np.ndarray:
        sample_rate = max(8000, int(payload.get("sample_rate") or 44100))
        hop_size = max(1, int(payload.get("hop_size") or 512))
        tempo = max(20.0, float(payload.get("tempo") or 120.0))
        ppq = max(1, int(payload.get("ppq") or 480))
        sec_per_tick = 60.0 / tempo / ppq
        frame_sec = hop_size / float(sample_rate)

        ph_map: dict[str, int] = assets["phonemes"]
        ph_var_map: dict[str, int] = assets["phonemes_variance"]
        lang_map: dict[str, int] = assets["languages"]
        dsdicts: dict[str, dict[str, list[str]]] = assets["dsdicts"]

        # Stage A: Word -> phoneme tokens & SP padding
        words = self._words_from_payload(payload)
        seq = _build_word_sequence(words, sec_per_tick, frame_sec, ph_map, ph_var_map, lang_map, dsdicts, pad_frames=12)
        phonemes: list[str] = seq["phonemes"]
        pad_frames = int(seq["pad_frames"])
        pad_samples = pad_frames * hop_size
        n_tokens = len(phonemes)
        tokens_ac = np.asarray(seq["tokens_ac"], dtype=np.int64)[None, :]
        tokens_var = np.asarray(seq["tokens_var"], dtype=np.int64)[None, :]

        def _encode_tokens(table: dict[str, int], fallback: np.ndarray) -> np.ndarray:
            if not table:
                return fallback
            sil = _resolve_silence_token(table)
            sp_id = int(table.get(sil, 0))
            return np.asarray([int(table.get(ph, sp_id)) for ph in phonemes], dtype=np.int64)[None, :]

        tokens_dur = _encode_tokens(assets.get("phonemes_dur") or {}, tokens_var)
        tokens_pitch = _encode_tokens(assets.get("phonemes_pitch") or {}, tokens_var)
        languages = np.asarray(seq["languages"], dtype=np.int64)[None, :]
        word_div = seq["word_div"]
        word_dur = seq["word_dur"]
        ph_midi = np.asarray(seq["ph_midi"], dtype=np.int64)[None, :]
        note_midi = np.asarray(seq["note_midi"], dtype=np.float32)
        note_dur = np.asarray(seq["note_dur"], dtype=np.int64)
        note_rest = np.asarray(seq["note_rest"], dtype=bool)

        req_spk = str(payload.get("speaker") or "").strip()
        spk_map = assets.get("spk_embeds") or {}
        chosen_spk = spk_map.get(req_spk) if req_spk else None
        spk_vec = np.asarray(chosen_spk if chosen_spk is not None else assets["spk_embed"], dtype=np.float32)
        hidden_size = spk_vec.size
        spk_tok = np.broadcast_to(spk_vec[None, None, :], (1, n_tokens, hidden_size)).copy()

        # Stage B: Duration prediction
        ling_dur = self.sessions.get(f"{bank_id}_linguistic_dur")
        dur_sess = self.sessions.get(f"{bank_id}_dur")
        if ling_dur is not None and dur_sess is not None:
            ld_names = {i.name for i in ling_dur.get_inputs()}
            ld_feed = {
                "tokens": tokens_dur,
                "word_div": np.asarray(word_div, dtype=np.int64)[None, :],
                "word_dur": np.asarray(word_dur, dtype=np.int64)[None, :],
            }
            if "languages" in ld_names:
                ld_feed["languages"] = languages
            enc_d, x_masks = ling_dur.run(None, {k: v for k, v in ld_feed.items() if k in ld_names})
            dur_feed = {"encoder_out": enc_d, "x_masks": x_masks, "ph_midi": ph_midi}
            dur_in_names = {i.name for i in dur_sess.get_inputs()}
            if "spk_embed" in dur_in_names:
                dur_feed["spk_embed"] = spk_tok
            raw_durs = dur_sess.run(None, {k: v for k, v in dur_feed.items() if k in dur_in_names})[0]
            ph_dur_list = _scale_predicted_durs(raw_durs, word_div, word_dur)
        else:
            ph_dur_list = _allocate_fallback_durs(word_div, word_dur)

        ph_dur_list = _refine_consonant_durations(phonemes, ph_dur_list, word_div)
        ph_dur = np.asarray(ph_dur_list, dtype=np.int64)[None, :]
        n_frames = int(ph_dur.sum())
        spk_frame = np.broadcast_to(spk_vec[None, None, :], (1, n_frames, hidden_size)).copy()

        # Align note_dur sum strictly with n_frames for pitch model
        dur_diff = n_frames - int(note_dur.sum())
        if dur_diff != 0 and note_dur.size > 0:
            max_i = int(np.argmax(note_dur))
            note_dur[max_i] = max(1, int(note_dur[max_i]) + dur_diff)

        # Stage C: Pitch contour + user tuning overlay
        raw_base_midi = payload.get("base_midi")
        if isinstance(raw_base_midi, list) and raw_base_midi:
            bm = np.asarray(raw_base_midi, dtype=np.float32)
            bm_padded = np.pad(bm, (pad_frames, pad_frames), mode="edge")
            base_midi = _resize_1d_edge(bm_padded, n_frames)
        else:
            base_midi = _resize_1d_edge(np.repeat(note_midi, note_dur), n_frames)

        raw_delta = payload.get("tuning_delta_semitones")
        if isinstance(raw_delta, list) and raw_delta:
            dm = np.asarray(raw_delta, dtype=np.float32)
            dm_padded = np.pad(dm, (pad_frames, pad_frames), mode="constant", constant_values=0.0)
            tuning_delta = _resize_1d_edge(dm_padded, n_frames)
        else:
            tuning_delta = np.zeros(n_frames, dtype=np.float32)

        midi_curve = base_midi
        ling_pitch = self.sessions.get(f"{bank_id}_linguistic_pitch")
        pitch_sess = self.sessions.get(f"{bank_id}_pitch")
        if ling_pitch is not None and pitch_sess is not None:
            lp_names = {i.name for i in ling_pitch.get_inputs()}
            lp_feed = {"tokens": tokens_pitch, "languages": languages, "ph_dur": ph_dur}
            enc_p, _ = ling_pitch.run(None, {k: v for k, v in lp_feed.items() if k in lp_names})
            p_in_names = {i.name for i in pitch_sess.get_inputs()}
            p_feed: dict[str, np.ndarray] = {}
            if "encoder_out" in p_in_names:
                p_feed["encoder_out"] = enc_p
            if "ph_dur" in p_in_names:
                p_feed["ph_dur"] = ph_dur
            if "note_midi" in p_in_names:
                p_feed["note_midi"] = note_midi[None, :]
            if "note_rest" in p_in_names:
                p_feed["note_rest"] = note_rest[None, :]
            if "note_dur" in p_in_names:
                p_feed["note_dur"] = note_dur[None, :]
            if "pitch" in p_in_names:
                p_feed["pitch"] = base_midi[None, :]
            if "expr" in p_in_names:
                p_feed["expr"] = np.ones((1, n_frames), dtype=np.float32)
            if "retake" in p_in_names:
                p_feed["retake"] = np.ones((1, n_frames), dtype=bool)
            if "spk_embed" in p_in_names:
                p_feed["spk_embed"] = spk_frame
            if "steps" in p_in_names:
                p_feed["steps"] = np.asarray(10, dtype=np.int64)
            pitch_pred = pitch_sess.run(None, p_feed)[0]
            pred_arr = np.asarray(pitch_pred, dtype=np.float32).reshape(-1)
            if pred_arr.size == n_frames and np.all(np.isfinite(pred_arr)):
                midi_curve = np.clip(pred_arr, 24.0, 96.0)

        midi_curve = midi_curve + tuning_delta
        if midi_curve.size >= 5:
            kernel = np.array([0.2, 0.6, 0.2], dtype=np.float32)
            padded = np.pad(midi_curve, (1, 1), mode="edge")
            midi_curve = np.convolve(padded, kernel, mode="valid").astype(np.float32)
        f0_hz = np.clip(440.0 * (2.0 ** ((midi_curve - 69.0) / 12.0)), 55.0, 1400.0).astype(np.float32)

        # Stage D: Variance prediction with tight stop/nasal closures & phonetically balanced contours
        variance_preds: dict[str, np.ndarray] = {}
        ling_var = self.sessions.get(f"{bank_id}_linguistic_variance")
        var_sess = self.sessions.get(f"{bank_id}_variance")
        if ling_var is not None and var_sess is not None:
            lv_names = {i.name for i in ling_var.get_inputs()}
            lv_feed = {"tokens": tokens_var, "languages": languages, "ph_dur": ph_dur}
            enc_v, _ = ling_var.run(None, {k: v for k, v in lv_feed.items() if k in lv_names})
            v_feed: dict[str, np.ndarray] = {}
            for inp in var_sess.get_inputs():
                name = inp.name
                if name == "encoder_out":
                    v_feed[name] = enc_v
                elif name == "ph_dur":
                    v_feed[name] = ph_dur
                elif name == "pitch":
                    v_feed[name] = midi_curve[None, :].astype(np.float32)
                elif name in {"breathiness", "tension", "energy", "voicing"}:
                    v_feed[name] = np.zeros((1, n_frames), dtype=np.float32)
                elif name == "retake":
                    retake_dim = inp.shape[-1] if isinstance(inp.shape, list) and len(inp.shape) == 3 and isinstance(inp.shape[-1], int) else 1
                    shape = (1, n_frames, retake_dim) if len(inp.shape) == 3 else (1, n_frames)
                    v_feed[name] = np.ones(shape, dtype=bool)
                elif name == "spk_embed":
                    v_feed[name] = spk_frame
                elif name == "steps":
                    v_feed[name] = np.asarray(30, dtype=np.int64)
            v_out_names = [o.name for o in var_sess.get_outputs()]
            v_outs = var_sess.run(None, v_feed)
            for out_name, out_val in zip(v_out_names, v_outs):
                arr = np.asarray(out_val, dtype=np.float32).reshape(1, -1)
                if arr.shape[1] == n_frames and np.all(np.isfinite(arr)):
                    variance_preds[out_name.removesuffix("_pred")] = arr

        breathiness, tension = _shape_variance_contours(phonemes, ph_dur_list, variance_preds)
        energy = variance_preds.get("energy", np.zeros((1, n_frames), dtype=np.float32)).astype(np.float32)
        voicing = variance_preds.get("voicing", np.zeros((1, n_frames), dtype=np.float32)).astype(np.float32)

        # Stage E: Acoustic -> Vocoder -> Trim
        max_depth = float(payload.get("max_depth") or 0.3)
        feed: dict[str, np.ndarray] = {}
        for inp in acoustic.get_inputs():
            name = inp.name
            if name == "tokens":
                feed[name] = tokens_ac
            elif name == "languages":
                feed[name] = languages
            elif name == "durations":
                feed[name] = ph_dur
            elif name in {"f0", "pitch"}:
                feed[name] = f0_hz[None, :]
            elif name == "breathiness":
                feed[name] = breathiness
            elif name == "tension":
                feed[name] = tension
            elif name == "energy":
                feed[name] = energy
            elif name == "voicing":
                feed[name] = voicing
            elif name == "gender":
                feed[name] = np.zeros((1, n_frames), dtype=np.float32)
            elif name == "velocity":
                feed[name] = np.ones((1, n_frames), dtype=np.float32)
            elif name == "key_shift":
                feed[name] = np.zeros((1, n_frames), dtype=np.float32)
            elif name == "speed":
                feed[name] = np.ones((1, n_frames), dtype=np.float32)
            elif name == "spk_embed":
                feed[name] = spk_frame
            elif name == "depth":
                feed[name] = np.asarray(max_depth, dtype=np.float32)
            elif name == "steps":
                feed[name] = np.asarray(25, dtype=np.int64)
            else:
                raise RuntimeError(f"声学模型包含未支持的输入张量: {name}")

        mel = acoustic.run(None, feed)[0]
        voc_inputs = [inp.name for inp in vocoder.get_inputs()]
        voc_feed = {}
        for vname in voc_inputs:
            if vname in {"f0", "pitch"}:
                voc_feed[vname] = f0_hz[None, :]
            else:
                voc_feed[vname] = mel
        wav = np.asarray(vocoder.run(None, voc_feed)[0], dtype=np.float32).reshape(-1)
        if not np.all(np.isfinite(wav)):
            raise RuntimeError("声码器输出包含 NaN/Inf。")

        if wav.size > 2 * pad_samples:
            wav = wav[pad_samples : wav.size - pad_samples]
        return _apply_vocal_cleanup(wav, sample_rate)

    def _synthesize_formant_fallback(self, payload: dict, sample_rate: int, hop_size: int) -> np.ndarray:
        f0 = np.asarray(payload.get("f0") or [220.0], dtype=np.float64)
        total_samples = max(int(sample_rate * 0.08), f0.size * max(1, hop_size))
        x_old = np.linspace(0.0, 1.0, f0.size)
        x_new = np.linspace(0.0, 1.0, total_samples)
        f0_samples = np.interp(x_new, x_old, np.maximum(50.0, f0))
        phase = 2.0 * np.pi * np.cumsum(f0_samples) / float(sample_rate)
        voice = (
            0.55 * np.sin(phase)
            + 0.28 * np.sin(2.0 * phase)
            + 0.14 * np.sin(3.0 * phase)
            + 0.07 * np.sin(4.0 * phase)
        )
        envelope = np.ones(total_samples, dtype=np.float64)
        fade = min(int(sample_rate * 0.025), total_samples // 4)
        if fade > 0:
            envelope[:fade] = np.linspace(0.0, 1.0, fade)
            envelope[-fade:] = np.linspace(1.0, 0.0, fade)
        return (voice * envelope * 0.42).astype(np.float32)


class VoiceWorkerHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        return

    def _reject_cross_origin(self) -> bool:
        if self.headers.get("Origin"):
            self._send_json(403, {"error": "禁止跨源访问本地人声推理服务。"})
            return True
        return False

    def _write_response(self, code: int, content_type: str, body: bytes) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _send_json(self, code: int, data: dict) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._write_response(code, "application/json; charset=utf-8", raw)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > MAX_BODY_BYTES:
            raise ValueError("请求体大小无效。")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象。")
        return data

    def do_GET(self) -> None:
        if self._reject_cross_origin():
            return
        if urlsplit(self.path).path == "/health":
            engine: VoiceWorkerEngine = self.server.engine  # type: ignore[attr-defined]
            self._send_json(200, {"ok": True, **engine.status()})
            return
        self._send_json(404, {"error": "接口不存在。"})

    def do_POST(self) -> None:
        if self._reject_cross_origin():
            return
        path = urlsplit(self.path).path
        engine: VoiceWorkerEngine = self.server.engine  # type: ignore[attr-defined]
        if path == "/unload":
            engine.unload()
            self._send_json(200, {"ok": True, **engine.status()})
            return
        if path == "/synthesize":
            try:
                payload = self._read_json()
                wav_bytes = engine.synthesize(payload)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except Exception as exc:
                self._send_json(500, {"error": f"人声推理失败: {exc}"})
                return
            self._write_response(200, "audio/wav", wav_bytes)
            return
        self._send_json(404, {"error": "接口不存在。"})


def run_server(host: str = "127.0.0.1", port: int = 8767, device: str = "auto", idle_unload_seconds: float = 90.0) -> None:
    engine = VoiceWorkerEngine(device=device, idle_unload_seconds=idle_unload_seconds)

    def watchdog() -> None:
        while True:
            time.sleep(5.0)
            try:
                engine.maybe_unload_idle()
            except Exception:
                pass

    threading.Thread(target=watchdog, daemon=True).start()
    server = ThreadingHTTPServer((host, port), VoiceWorkerHandler)
    server.engine = engine  # type: ignore[attr-defined]
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        engine.unload()
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="musicCraft local DiffSinger ONNX worker")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu"])
    parser.add_argument("--idle-unload-seconds", type=float, default=90.0)
    args = parser.parse_args()
    run_server(host=args.host, port=args.port, device=args.device, idle_unload_seconds=args.idle_unload_seconds)


if __name__ == "__main__":
    main()
