"""Vocal lyric slot analysis, strict alignment, and AI-assisted lyric studio."""

from __future__ import annotations

import re

from pypinyin import Style, pinyin as pypinyin_query

from .remote_planner import RemotePlanner
from .rhyme import HAN, RhymeBook
from .vocal_compile import segment_vocal_phrases

TONE_LABELS = {1: "阴平", 2: "阳平", 3: "上声", 4: "去声"}
TOKEN_PATTERN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]|[-ー]|[a-zA-Z0-9_]+")


def _polyphones_for(char: str) -> list[str]:
    if not char or len(char) != 1 or not HAN.fullmatch(char):
        return []
    raw = pypinyin_query(char, style=Style.NORMAL, heteronym=True, v_to_u=True)
    if not raw or not raw[0]:
        return []
    seen: list[str] = []
    for item in raw[0]:
        if item not in seen:
            seen.append(item)
    return seen if len(seen) > 1 else []


def _tone_contour_warning(contour: str, entries: list) -> str | None:
    if not entries or contour == "flat":
        return None
    tones = {entry["tone"] for entry in entries if entry.get("tone") in TONE_LABELS}
    if not tones:
        return None
    if contour == "up" and tones == {3}:
        return "上声遇上行大跳，演唱时可能略显吃力"
    if contour == "down" and tones == {1}:
        return "阴平遇下行音高，注意咬字清晰度"
    return None


def analyze_vocal_lyrics(
    notes: list[dict],
    tempo: float = 120.0,
    ppq: int = 480,
    *,
    locked_phrases: list[str] | None = None,
    rhyme_book: RhymeBook | None = None,
) -> dict:
    """Analyze vocal notes into phrase slots with contour, polyphones, and Zhonghua Xinyun rhymes."""
    phrases = segment_vocal_phrases(notes, tempo, ppq)
    locked_set = set(locked_phrases or [])
    analyzed_phrases: list[dict] = []
    rhyme_lines: list[str] = []

    for phrase in phrases:
        slots: list[dict] = []
        prev_pitch: int | None = None
        last_han = ""
        last_entries: list = []
        last_contour = "flat"

        for note in phrase["notes"]:
            pitch = int(note["pitch"])
            duration = max(1, int(note.get("duration", 1)))
            is_long = duration >= int(ppq * 1.5)
            if prev_pitch is None or abs(pitch - prev_pitch) <= 1:
                contour = "flat"
            elif pitch > prev_pitch:
                contour = "up"
            else:
                contour = "down"
            prev_pitch = pitch

            vocal = note.get("vocal") or {}
            lyric = str(vocal.get("lyric") or "").strip()
            explicit_pinyin = str(vocal.get("pinyin") or "").strip()
            polyphones = _polyphones_for(lyric)

            if lyric and lyric not in {"-", "ー"} and HAN.search(lyric):
                last_han = HAN.findall(lyric)[-1]
                last_contour = contour

            slots.append({
                "note_id": note.get("id", ""),
                "pitch": pitch,
                "tick": int(note["tick"]),
                "duration": duration,
                "is_long": is_long,
                "contour": contour,
                "lyric": lyric,
                "pinyin": explicit_pinyin,
                "polyphones": polyphones,
            })

        rhyme_info = None
        tone_warning = None
        if rhyme_book is not None and last_han:
            last_entries = rhyme_book.entries(char=last_han)
            rhyme_lines.append("".join(s["lyric"] for s in slots if s["lyric"] and s["lyric"] not in {"-", "ー"}))
            if last_entries:
                rhyme_info = {
                    "char": last_han,
                    "rhyme_ids": list(dict.fromkeys(e["rhyme_id"] for e in last_entries)),
                    "rhyme_names": list(dict.fromkeys(e["rhyme_name"] for e in last_entries)),
                    "tones": [TONE_LABELS.get(e["tone"], "") for e in last_entries if e.get("tone") in TONE_LABELS],
                }
                tone_warning = _tone_contour_warning(last_contour, last_entries)

        analyzed_phrases.append({
            "id": phrase["id"],
            "index": phrase["index"],
            "start_tick": phrase["start_tick"],
            "end_tick": phrase["end_tick"],
            "start_sec": phrase["start_sec"],
            "end_sec": phrase["end_sec"],
            "slot_count": len(slots),
            "long_indices": [i for i, s in enumerate(slots) if s["is_long"]],
            "locked": phrase["id"] in locked_set,
            "slots": slots,
            "rhyme_info": rhyme_info,
            "tone_warning": tone_warning,
        })

    common_rhyme_ids: list[str] = []
    if rhyme_book is not None and len(rhyme_lines) >= 2:
        checked = rhyme_book.check("\n".join(rhyme_lines))
        common_rhyme_ids = checked.get("common_rhyme_ids", [])

    return {"phrases": analyzed_phrases, "common_rhyme_ids": common_rhyme_ids}


def align_lyric_tokens(
    raw_tokens: list[str] | str,
    slot_notes: list[dict],
    *,
    auto_sustain: bool = True,
    long_threshold: int = 720,
    fill_all: bool = True,
) -> list[str]:
    """Align raw lyric text or tokens strictly to the phrase's note slot count."""
    n = len(slot_notes)
    if n == 0:
        return []

    if isinstance(raw_tokens, str):
        tokens = [t if t != "ー" else "-" for t in TOKEN_PATTERN.findall(raw_tokens)]
    else:
        tokens = []
        for item in raw_tokens:
            text = str(item).strip()
            if not text:
                continue
            found = TOKEN_PATTERN.findall(text)
            if found:
                tokens.extend("-" if t == "ー" else t for t in found)
            else:
                tokens.append("-" if text == "ー" else text)

    # Strip meaningless leading sustain markers before the first real lyric token.
    while tokens and tokens[0] == "-":
        tokens.pop(0)

    if len(tokens) == n:
        return tokens
    if len(tokens) > n:
        return tokens[:n]

    result = list(tokens)
    if auto_sustain and result:
        # Insert '-' after long notes where space permits.
        needed = n - len(result)
        expanded: list[str] = []
        tok_idx = 0
        for note in slot_notes:
            if tok_idx < len(result):
                expanded.append(result[tok_idx])
                tok_idx += 1
            elif needed > 0:
                expanded.append("-")
                needed -= 1
            if needed > 0 and expanded and expanded[-1] != "-" and int(note.get("duration", 0)) >= long_threshold:
                if len(expanded) + (len(result) - tok_idx) < n:
                    expanded.append("-")
                    needed -= 1
        result = expanded
    while len(result) < n:
        if any(result) and (auto_sustain or fill_all):
            result.append("-")
        elif fill_all:
            result.append("啦")
        else:
            result.append("")
    return result[:n]


def generate_vocal_lyrics(
    planner: RemotePlanner,
    analyzed_phrases: list[dict],
    *,
    theme: str = "",
    style: str = "pop",
    rhyme_department: str = "",
    auto_sustain: bool = True,
    locked_ids: set[str] | None = None,
) -> dict[str, list[str]]:
    """Generate full or partial lyrics for unlocked vocal phrases using RemotePlanner."""
    locked = locked_ids or set()
    unlocked = [p for p in analyzed_phrases if p["id"] not in locked]
    if not unlocked:
        return {}

    spec_lines = []
    for p in analyzed_phrases:
        if p["id"] in locked:
            text = "".join(s["lyric"] for s in p["slots"] if s["lyric"])
            spec_lines.append(f"- {p['id']} [已锁定，请保持上下文连贯]: {text}")
        else:
            sustain_indices = [i for i in p.get("long_indices", []) if i > 0]
            spec_lines.append(
                f"- {p['id']} [待填词]: 必须严格 {p['slot_count']} 个音符槽位"
                + (f"，可在这些非句首长音位置适当用'-'延音={sustain_indices}" if sustain_indices and auto_sustain else "")
            )

    sustain_rule = '非句首的长音处可用 "-" 表示延音（严禁在句首或第一个汉字之前使用 "-"），其余音符全部填满，不得留空' if auto_sustain else '严格一字一音，全部音符填满，不得留空或使用 "-"'
    spec_text = "\n".join(spec_lines)
    user_prompt = (
        f"请为人声旋律填词。\n"
        f"主题意境：{theme or '自然抒情'}\n"
        f"音乐风格：{style}\n"
        f"目标押韵：{rhyme_department or '句尾自然押同一韵部'}\n"
        f"长音规则：{sustain_rule}\n\n"
        f"乐句结构（每个待填词乐句的所有槽位都必须填满）：\n{spec_text}\n\n"
        '只输出合法 JSON：{"phrases": [{"id": "phrase-1", "tokens": ["春", "风", ...]}]}'
    )
    data = planner.chat_json([
        {"role": "system", "content": "你是专业华语作词人。你必须严格按每句给定的 slot_count 输出 JSON 数组，填满所有音符槽位（不得留空），每个元素为一个汉字、英文单词或延音符号 \"-\"。"},
        {"role": "user", "content": user_prompt},
    ])

    raw_items = data.get("phrases")
    by_id: dict[str, object] = {}
    ordered_items: list[object] = []
    if isinstance(raw_items, list):
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            val = item.get("tokens")
            if val is None:
                val = item.get("text") if "text" in item else item.get("lyrics")
            ordered_items.append(val)
            raw_id = item.get("id")
            if raw_id is not None:
                key = str(raw_id).strip()
                by_id[key] = val
                m = re.search(r"(\d+)$", key)
                if m:
                    by_id.setdefault(f"phrase-{m.group(1)}", val)

    out: dict[str, list[str]] = {}
    for idx, p in enumerate(unlocked):
        raw_tokens = by_id.get(p["id"])
        if raw_tokens is None and idx < len(ordered_items):
            raw_tokens = ordered_items[idx]
        if not isinstance(raw_tokens, (list, str)):
            raw_tokens = []
        out[p["id"]] = align_lyric_tokens(raw_tokens, p["slots"], auto_sustain=auto_sustain, fill_all=True)
    return out


def assist_vocal_lyric(
    planner: RemotePlanner,
    action: str,
    target_phrase: dict,
    *,
    context_phrases: list[dict] | None = None,
    rhyme_book: RhymeBook | None = None,
    hint: str = "",
) -> dict:
    """Interactive AI lyric assistant for human editing: variants, rhyme_suggest, or polish."""
    slots = target_phrase.get("slots", [])
    slot_count = len(slots)
    current_text = "".join(s.get("lyric") or "□" for s in slots)
    ctx_lines = [
        f"{p['id']}: {''.join(s.get('lyric') or '□' for s in p.get('slots', []))}"
        for p in (context_phrases or [])
        if p.get("id") != target_phrase.get("id")
    ]
    ctx_block = ("\n上下文乐句：\n" + "\n".join(ctx_lines)) if ctx_lines else ""

    if action == "variants":
        data = planner.chat_json([
            {"role": "system", "content": "你是华语作词助手。输出合法 JSON：{\"variants\": [[...], [...], [...]]}。"},
            {
                "role": "user",
                "content": (
                    f"目标乐句 {target_phrase.get('id')} 共有 {slot_count} 个音符槽位，当前内容为：{current_text}。"
                    f"{ctx_block}\n提示：{hint or '保持字数与长音节奏感，给出3条不同意境候选'}\n"
                    f"每条候选必须是长度为 {slot_count} 的单字/延音'-'数组。"
                ),
            },
        ])
        raw_variants = data.get("variants") if isinstance(data.get("variants"), list) else []
        aligned = [align_lyric_tokens(v, slots) for v in raw_variants[:3] if isinstance(v, (list, str))]
        return {"variants": aligned}

    if action == "rhyme_suggest":
        rhyme_chars: list[str] = []
        rhyme_name = ""
        if rhyme_book is not None:
            last_info = target_phrase.get("rhyme_info")
            if isinstance(last_info, dict) and last_info.get("rhyme_ids"):
                rid = last_info["rhyme_ids"][0]
                rhyme_name = (last_info.get("rhyme_names") or [""])[0]
                entries = rhyme_book.entries(rhyme_id=rid)
                rhyme_chars = [e["char"] for e in entries[:40]]
        data = planner.chat_json([
            {"role": "system", "content": "你是华语作词押韵助手。输出合法 JSON：{\"suggestions\": [\"词1\", ...]}。"},
            {
                "role": "user",
                "content": (
                    f"当前乐句：{current_text}。目标韵部：{rhyme_name or '自然押韵'}。"
                    f"{('参考同韵字：' + ''.join(rhyme_chars)) if rhyme_chars else ''}"
                    f"{ctx_block}\n请推荐 6 到 8 个适合放在句尾的双字词或单字（贴合语境）。"
                ),
            },
        ])
        suggestions = [str(x).strip() for x in (data.get("suggestions") or []) if str(x).strip()][:8]
        return {"suggestions": suggestions, "rhyme_name": rhyme_name}

    if action == "polish":
        data = planner.chat_json([
            {"role": "system", "content": "你是华语作词润色助手。输出合法 JSON：{\"tokens\": [...]}。"},
            {
                "role": "user",
                "content": (
                    f"请润色优化以下乐句（共 {slot_count} 槽位），保留原意但改善声调流畅度与唱词自然度：{current_text}。"
                    f"{ctx_block}\n补充要求：{hint or '更顺口、减少倒字'}\n"
                    f"输出长度为 {slot_count} 的单字/延音'-'数组。"
                ),
            },
        ])
        raw_tokens = data.get("tokens") if isinstance(data.get("tokens"), (list, str)) else []
        return {"tokens": align_lyric_tokens(raw_tokens, slots)}

    raise ValueError(f"不支持的辅助操作：{action}")
