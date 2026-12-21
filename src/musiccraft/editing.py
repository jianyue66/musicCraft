"""Validate and apply the small edit language returned by the music model."""

import math
import random
import re
from copy import deepcopy
from dataclasses import asdict

from .local_midi import validate_generation_options
from .lyrics import align_lyric_tokens
from .midi import INSTRUMENTS, PITCHED_CHANNELS, PPQ, SCALES, arrange
from .pitch_contour import CONTOUR_STYLES, generate_track_pitch_envelopes, validate_anchors
from .planner import KEY_SIGNATURES, MAJOR_KEYS, MAX_NOTES_PER_TRACK, METERS, MINOR_KEYS, PITCHES, STYLES, TRACK_ROLES, MusicPlan
from .vocal_arrange import arrange_from_vocal, infer_vocal_chords
from .vocal_compile import segment_vocal_phrases
from .vocal_compose import compose_vocal_from_lyrics
from .voice import PITCH_ENVELOPE_SIZE, enforce_vocal_monophony, lyric_pinyin, normalize_ai_vocal_notes, validate_vocal, validate_vocal_tuning

MAX_OPERATIONS = 100
MAX_NEURAL_OPERATIONS = 3
BATCH_NOTE_FIELDS = {
    "delete_notes": set(),
    "transpose_notes": {"semitones"},
    "move_notes": {"offset_ticks"},
    "quantize_notes": {"grid_ticks"},
    "scale_durations": {"percent"},
    "change_velocity": {"velocity", "delta", "ramp"},
    "duplicate_notes": {"offset_ticks", "target_track"},
    "set_vocal": {"vocal", "lyrics"},
}


class EditError(ValueError):
    pass


def apply_edits(
    plan: dict,
    score: dict,
    operations: list[dict],
    *,
    composer=None,
    timeline_range: dict | None = None,
    voice_banks: list[dict] | None = None,
    planner=None,
    lyrics_draft: dict | None = None,
) -> tuple[dict, dict]:
    if len(operations) > MAX_OPERATIONS:
        raise EditError("编辑操作数量超过限制。")
    plan = deepcopy(plan)
    score = deepcopy(score)
    neural_ops = 0

    def use_neural(count: int = 1) -> None:
        nonlocal neural_ops
        neural_ops += count
        if neural_ops > MAX_NEURAL_OPERATIONS:
            raise EditError(f"单次指令包含过多编曲操作（最多 {MAX_NEURAL_OPERATIONS} 次），请分步描述。")

    for operation in operations:
        if not isinstance(operation, dict) or not isinstance(operation.get("type"), str):
            raise EditError("编辑操作格式无效。")
        kind = operation["type"]
        if kind == "update_plan":
            unexpected = set(operation) - {"type", "changes", "fill_new_bars"}
            if unexpected:
                raise EditError(f"update_plan 包含不支持的字段：{', '.join(sorted(unexpected))}。")
            fill_new_bars = operation.get("fill_new_bars", True)
            if type(fill_new_bars) is not bool:
                raise EditError("fill_new_bars 必须是布尔值。")
            old_bars = plan["bars"]
            old_meter = list(plan["meter"])
            _update_plan(plan, operation.get("changes"), score.get("tracks"))
            if score and (old_meter, old_bars) != (list(plan["meter"]), plan["bars"]):
                score["length_ticks"] = score_length(plan, score["ppq"])
            if score:
                if "tracks" in operation["changes"]:
                    existing = {track["role"]: track for track in score["tracks"]}
                    missing = [role for role in plan["tracks"] if role not in existing]
                    score["tracks"] = [existing[role] for role in plan["tracks"] if role in existing]
                else:
                    missing = []
                if score["tracks"] and list(plan["meter"]) == old_meter and plan["bars"] > old_bars and fill_new_bars:
                    if composer is not None:
                        use_neural()
                        score = composer.extend_bars(plan, score, old_bars, plan["bars"])
                if "tracks" in operation["changes"]:
                    if missing and composer is not None:
                        existing = {track["role"]: track for track in score["tracks"]}
                        for role in missing:
                            existing[role] = {
                                "role": role,
                                "name": INSTRUMENTS[role][0],
                                "notes": [],
                                "instrument": None,
                                "muted": False,
                            }
                        score["tracks"] = [existing[role] for role in plan["tracks"]]
                        use_neural()
                        cond_vocal, bar_degrees = _vocal_condition_hints(plan, score, missing)
                        score = composer.generate_tracks(
                            plan,
                            score,
                            missing,
                            condition_on_vocal=cond_vocal,
                            bar_degrees=bar_degrees,
                        )
                    else:
                        _sync_tracks(plan, score)
        elif kind == "compose_section":
            use_neural()
            score = _compose_section(plan, score, operation, composer=composer, timeline_range=timeline_range)
        elif kind == "set_instrument":
            track = _track(score, operation.get("track"))
            instrument = operation.get("instrument")
            if instrument not in (*TRACK_ROLES, "vocal"):
                raise EditError("乐器无效。")
            track["instrument"] = instrument
            _validate_track_channel_limits(score)
            if instrument == "vocal":
                validate_vocal(track)
        elif kind == "add_track":
            score = _add_track(plan, score, operation, composer=composer, use_neural=use_neural)
        elif kind == "remove_track":
            _remove_track(plan, score, operation)
        elif kind == "clear_track":
            _clear_track(plan, score, operation)
        elif kind == "rename_track":
            _rename_track(score, operation)
        elif kind == "reorder_tracks":
            _reorder_tracks(plan, score, operation)
        elif kind == "set_track_mute":
            _set_track_mute(score, operation)
        elif kind == "solo_tracks":
            _solo_tracks(score, operation)
        elif kind == "clone_track":
            _clone_track(plan, score, operation)
        elif kind == "set_track_mix":
            _set_track_mix(score, operation)
        elif kind == "transpose_project":
            _transpose_project(plan, score, operation)
        elif kind == "copy_bars":
            _copy_bars(plan, score, operation)
        elif kind == "insert_bars":
            _insert_bars(plan, score, operation)
        elif kind == "delete_bars":
            _delete_bars(plan, score, operation)
        elif kind == "arpeggiate_notes":
            _arpeggiate_notes(plan, score, operation)
        elif kind == "strum_notes":
            _strum_notes(plan, score, operation)
        elif kind == "humanize_notes":
            _humanize_notes(plan, score, operation)
        elif kind == "articulate_notes":
            _articulate_notes(plan, score, operation)
        elif kind == "set_voice_config":
            _set_voice_config(score, operation, voice_banks=voice_banks)
        elif kind == "fill_lyrics":
            _fill_lyrics(plan, score, operation)
        elif kind == "harmonize_vocal":
            _harmonize_vocal(plan, score, operation)
        elif kind == "fit_vocal_range":
            _fit_vocal_range(plan, score, operation)
        elif kind == "shape_vocal_expression":
            _shape_vocal_expression(plan, score, operation)
        elif kind == "draw_pitch_envelope":
            _draw_pitch_envelope(plan, score, operation)
        elif kind == "compose_vocal_from_lyrics":
            plan, score = _compose_vocal_from_lyrics_op(
                plan,
                score,
                operation,
                planner=planner,
                voice_banks=voice_banks,
                lyrics_draft=lyrics_draft,
            )
        elif kind == "arrange_for_vocal":
            use_neural()
            plan, score = _arrange_for_vocal_op(
                plan,
                score,
                operation,
                composer=composer,
                planner=planner,
                lyrics_draft=lyrics_draft,
            )
        elif kind == "update_note":
            _update_note(score, operation)
        elif kind == "insert_notes":
            _insert_notes(plan, score, operation)
        elif kind in BATCH_NOTE_FIELDS:
            _edit_selected_notes(plan, score, operation)
        else:
            raise EditError(f"不支持的编辑操作：{kind}")
    if score:
        for track in score.get("tracks", []):
            if _track_instrument(track) == "vocal" and track.get("notes"):
                track["notes"] = enforce_vocal_monophony(track["notes"])
    if score and any(
        note["tick"] + note["duration"] > score["length_ticks"]
        for track in score["tracks"] for note in track["notes"]
    ):
        raise EditError("工程长度不足以容纳现有音符。")
    return plan, score


def _sync_tracks(plan: dict, score: dict) -> None:
    existing = {track["role"]: track for track in score["tracks"]}
    missing = [role for role in plan["tracks"] if role not in existing]
    if missing:
        new_plan = MusicPlan(plan["tempo"], plan["key"], plan["mode"], tuple(plan["meter"]),
                             plan["bars"], plan["style"], tuple(missing), ())
        generated = arrange(new_plan)
        for track in generated.tracks:
            part = asdict(track)
            if score["ppq"] != generated.ppq:
                ratio = score["ppq"] / generated.ppq
                for note in part["notes"]:
                    start = round(note["tick"] * ratio)
                    end = round((note["tick"] + note["duration"]) * ratio)
                    note["tick"] = min(start, score["length_ticks"] - 1)
                    note["duration"] = max(1, end - note["tick"])
            existing[track.role] = part
    score["tracks"] = [existing[role] for role in plan["tracks"]]


def _compose_section(
    plan: dict,
    score: dict,
    operation: dict,
    *,
    composer,
    timeline_range: dict | None,
) -> dict:
    if not score:
        raise EditError("尚未生成乐谱，无法局部编曲。")
    if composer is None:
        raise EditError("当前操作需要本地或兜底编曲引擎支持。")
    allowed = {"type", "tracks", "bars", "density", "track_density", "temperature", "style", "remix", "allow_vocal_overwrite"}
    unexpected = set(operation) - allowed
    if unexpected:
        raise EditError(f"compose_section 包含不支持的字段：{', '.join(sorted(unexpected))}。")

    target_tracks = operation.get("tracks")
    if (
        not isinstance(target_tracks, list)
        or not target_tracks
        or any(not isinstance(role, str) or not role for role in target_tracks)
        or len(set(target_tracks)) != len(target_tracks)
    ):
        raise EditError("compose_section 的 tracks 必须是非空且不重复的轨道列表。")
    allow_vocal = operation.get("allow_vocal_overwrite", False)
    if type(allow_vocal) is not bool:
        raise EditError("allow_vocal_overwrite 必须是布尔值。")
    resolved_tracks: list[dict] = []
    role_remap: dict[str, str] = {}
    seen_roles: set[str] = set()
    for ref in target_tracks:
        track = _track(score, ref)
        resolved_role = track["role"]
        if resolved_role in seen_roles:
            raise EditError("compose_section 的 tracks 不能包含重复轨道。")
        seen_roles.add(resolved_role)
        resolved_tracks.append(track)
        role_remap[ref] = resolved_role
        if track.get("muted", False):
            raise EditError("静音轨道不能作为重编目标，请先取消静音。")
        if _track_instrument(track) == "vocal" and not allow_vocal:
            raise EditError("人声轨道默认禁止重编；如需重编请设置 allow_vocal_overwrite: true。")
    resolved_roles = [track["role"] for track in resolved_tracks]

    bars_spec = operation.get("bars")
    if bars_spec == "all":
        first_bar, last_bar = 0, plan["bars"] - 1
    elif bars_spec is None:
        if not isinstance(timeline_range, dict):
            raise EditError("compose_section 必须指定 bars 或选区。")
        start_tick = timeline_range.get("start_tick")
        end_tick = timeline_range.get("end_tick")
        if type(start_tick) is not int or type(end_tick) is not int:
            raise EditError("时间选区无效。")
        bar_ticks = score_length({**plan, "bars": 1}, score["ppq"])
        if not (0 <= start_tick < end_tick <= plan["bars"] * bar_ticks):
            raise EditError("时间选区超出乐谱范围。")
        first_bar = start_tick // bar_ticks
        last_bar = (end_tick - 1) // bar_ticks
    else:
        first, last = _range(bars_spec, 1, plan["bars"], "bars")
        first_bar, last_bar = first - 1, last - 1
    if bars_spec != "all" and last_bar - first_bar + 1 > 16:
        raise EditError('单次局部重编跨度不能超过 16 小节，请缩窄选区或使用 bars: "all"。')

    style = operation.get("style")
    if style is not None and style not in STYLES:
        raise EditError("compose_section 的 style 无效。")

    raw_options = {key: operation[key] for key in ("density", "track_density", "temperature", "remix") if key in operation}
    if isinstance(raw_options.get("track_density"), dict):
        raw_options["track_density"] = {
            role_remap.get(k, k): v for k, v in raw_options["track_density"].items()
        }
    options = validate_generation_options(
        raw_options,
        allowed_keys={"density", "track_density", "temperature", "remix"},
        allowed_track_roles=resolved_roles,
        allow_remix=True,
        error_cls=EditError,
    )

    return composer.compose_section(
        plan,
        score,
        first_bar=first_bar,
        last_bar=last_bar,
        target_tracks=resolved_roles,
        allow_vocal_overwrite=allow_vocal,
        style=style,
        options=options,
    )


def _update_plan(plan: dict, changes: object, score_tracks: list | None) -> None:
    if not isinstance(changes, dict) or not changes:
        raise EditError("update_plan 缺少 changes。")
    allowed = {"tempo", "key", "mode", "meter", "bars", "style", "tracks"}
    if set(changes) - allowed:
        raise EditError("MusicPlan 包含不支持的字段。")
    candidate = {**plan, **changes}
    validate_plan(candidate, editable=score_tracks is not None)
    if score_tracks is not None and "tracks" in changes:
        existing = {track["role"] for track in score_tracks}
        if any(role not in existing and role not in TRACK_ROLES for role in candidate["tracks"]):
            raise EditError("新增编曲轨道必须使用已知的乐器角色。")
    plan.update(changes)


def validate_plan(candidate: dict, *, editable: bool = False) -> None:
    if type(candidate.get("tempo")) is not int or not 40 <= candidate["tempo"] <= 220:
        raise EditError("速度必须是 40–220 的整数。")
    if type(candidate.get("bars")) is not int or not 1 <= candidate["bars"] <= 32:
        raise EditError("小节数必须是 1–32 的整数。")
    if candidate.get("mode") not in KEY_SIGNATURES or candidate.get("key") not in KEY_SIGNATURES[candidate["mode"]]:
        raise EditError("调性无效。")
    meter = candidate.get("meter")
    if not isinstance(meter, list) or tuple(meter) not in METERS:
        raise EditError("拍号无效。")
    if candidate.get("style") not in STYLES:
        raise EditError("风格无效。")
    warnings = candidate.get("warnings", [])
    if (not isinstance(warnings, list) or any(
        not isinstance(warning, str) or re.search(r"[\ud800-\udfff]", warning)
        for warning in warnings
    )):
        raise EditError("乐谱提示无效。")
    tracks = candidate.get("tracks")
    if (
        not isinstance(tracks, list) or (not editable and not tracks)
        or len(tracks) > len(PITCHED_CHANNELS) + 1
        or any(not isinstance(role, str) or (
            role not in TRACK_ROLES and not (editable and re.fullmatch(r"track-[1-9][0-9]{0,8}", role))
        ) for role in tracks)
        or len(set(tracks)) != len(tracks)
    ):
        raise EditError("音轨列表无效。")


def validate_score(plan: dict, score: dict) -> None:
    if type(score.get("ppq")) is not int or score["ppq"] != PPQ:
        raise EditError(f"乐谱每拍刻度数必须是 {PPQ}。")
    length = score_length(plan, PPQ)
    if type(score.get("length_ticks")) is not int or score["length_ticks"] != length:
        raise EditError("乐谱长度与编曲计划不一致。")
    tracks = score.get("tracks")
    if not isinstance(tracks, list) or any(not isinstance(track, dict) for track in tracks):
        raise EditError("音轨数据无效。")
    if [track.get("role") for track in tracks] != plan["tracks"]:
        raise EditError("编曲计划与乐谱的音轨列表不一致。")
    for track in tracks:
        name = track.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 100 or re.search(r"[\x00-\x1f\x7f\ud800-\udfff]", name):
            raise EditError("轨道名称必须是 1–100 字的有效文本。")
        instrument = track.get("instrument")
        if (track["role"] if instrument is None else instrument) not in (*TRACK_ROLES, "vocal"):
            raise EditError("乐器无效。")
        notes = track.get("notes")
        if not isinstance(notes, list) or len(notes) > MAX_NOTES_PER_TRACK:
            raise EditError(f"每轨最多支持 {MAX_NOTES_PER_TRACK} 个音符。")
        ids = set()
        for note in notes:
            if not isinstance(note, dict):
                raise EditError("音符数据无效。")
            _validate_note(note, limit_duration=False)
            if note["id"] in ids or note["tick"] + note["duration"] > length:
                raise EditError("音符 ID 重复，或音符超出工程长度。")
            ids.add(note["id"])
        if _track_instrument(track) == "vocal":
            if track.get("voice_engine") == "utau":
                track["voice_engine"] = "diffsinger" if track.get("voice_bank") else "synth"
            validate_vocal(track)
        if type(track.get("muted", False)) is not bool:
            raise EditError("轨道静音状态无效。")
        if "volume" in track and track["volume"] is not None:
            if type(track["volume"]) is not int or not 0 <= track["volume"] <= 150:
                raise EditError("轨道音量必须是 0–150 的整数。")
        if "pan" in track and track["pan"] is not None:
            if type(track["pan"]) is not int or not -100 <= track["pan"] <= 100:
                raise EditError("轨道声像必须是 -100–100 的整数。")


def score_length(plan: dict, ppq: int) -> int:
    numerator, denominator = plan["meter"]
    return plan["bars"] * numerator * ppq * 4 // denominator


def _track(score: dict, role: object) -> dict:
    if not isinstance(role, str) or not role.strip():
        raise EditError("音轨无效。")
    tracks = score.get("tracks", [])
    for track in tracks:
        if track.get("role") == role:
            return track
    matches = [track for track in tracks if track.get("name") == role]
    if len(matches) == 1:
        return matches[0]
    inst_matches = [track for track in tracks if _track_instrument(track) == role]
    if len(inst_matches) == 1:
        return inst_matches[0]
    raise EditError(f"找不到音轨：{role}")


def _note(track: dict, note_id: object) -> dict:
    for note in track.get("notes", []):
        if note.get("id") == note_id:
            return note
    raise EditError(f"找不到音符：{note_id}")


def _update_note(score: dict, operation: dict) -> None:
    track = _track(score, operation.get("track")); note = _note(track, operation.get("note_id"))
    changes = operation.get("changes")
    if not isinstance(changes, dict) or set(changes) - {"pitch", "tick", "duration", "velocity", "vocal"}:
        raise EditError("音符 changes 无效。")
    is_vocal = (track.get("instrument") or track["role"]) == "vocal"
    if "vocal" in changes:
        if not is_vocal:
            raise EditError("只有人声轨道支持编辑 vocal 调音参数。")
        vocal_val = changes["vocal"]
        scalar_changes = {k: v for k, v in changes.items() if k != "vocal"}
        note.update(scalar_changes)
        if vocal_val is None:
            note.pop("vocal", None)
        else:
            merged = {**(note.get("vocal") or {}), **validate_vocal_tuning(vocal_val, error_cls=EditError)}
            note["vocal"] = validate_vocal_tuning(merged, error_cls=EditError)
    else:
        note.update(changes)
    _validate_note(note, limit_duration="duration" in changes)


def _integer(value: object, minimum: int, maximum: int, field: str) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise EditError(f"{field} 必须是 {minimum}–{maximum} 之间的整数。")
    return value


def _range(value: object, minimum: int, maximum: int, field: str) -> tuple[int, int]:
    if not isinstance(value, list) or len(value) != 2:
        raise EditError(f"{field} 必须是包含起点和终点的数组。")
    start = _integer(value[0], minimum, maximum, field)
    return start, _integer(value[1], start, maximum, field)


def _select_notes(plan: dict, score: dict, track: dict, operation: dict) -> list[dict]:
    if ("note_ids" in operation) == ("selection" in operation):
        raise EditError("请选择 note_ids 或 selection，且只能使用其中一种。")
    notes = track["notes"]
    if "note_ids" in operation:
        ids = operation["note_ids"]
        if not isinstance(ids, list) or not ids or any(not isinstance(note_id, str) for note_id in ids):
            raise EditError("note_ids 必须是非空的音符 ID 列表。")
        by_id = {note.get("id"): note for note in notes}
        for note_id in ids:
            if note_id not in by_id:
                raise EditError(f"找不到音符：{note_id}")
        return [by_id[note_id] for note_id in dict.fromkeys(ids)]

    selection = operation["selection"]
    if not isinstance(selection, dict) or not selection or set(selection) - {"all", "bars", "ticks", "pitch"}:
        raise EditError("selection 必须明确指定 all、bars、ticks 或 pitch。")
    if "all" in selection and (selection["all"] is not True or len(selection) != 1):
        raise EditError("要选择整轨，请单独指定 all: true。")
    if "bars" in selection and "ticks" in selection:
        raise EditError("bars 和 ticks 只能指定一种。")
    start, end = 0, score["length_ticks"]
    if "bars" in selection:
        first, last = _range(selection["bars"], 1, plan["bars"], "bars")
        bar_ticks = score_length({**plan, "bars": 1}, score["ppq"])
        start, end = (first - 1) * bar_ticks, last * bar_ticks
    elif "ticks" in selection:
        start, end = _range(selection["ticks"], 0, score["length_ticks"], "ticks")
        if start == end:
            raise EditError("ticks 终点必须大于起点。")
    low, high = _range(selection["pitch"], 0, 127, "pitch") if "pitch" in selection else (0, 127)
    selected = [note for note in notes if start <= note["tick"] < end and low <= note["pitch"] <= high]
    if not selected:
        raise EditError("指定范围内没有匹配的音符。")
    return selected


def _insert_notes(plan: dict, score: dict, operation: dict) -> None:
    track = _track(score, operation.get("track")); notes = operation.get("notes")
    if not isinstance(notes, list) or not notes or len(track["notes"]) + len(notes) > MAX_NOTES_PER_TRACK:
        raise EditError("插入音符数量无效。")
    is_vocal = (track.get("instrument") or track["role"]) == "vocal"
    snap = operation.get("snap", True)
    if type(snap) is not bool:
        raise EditError("snap 必须是布尔值。")
    step = max(1, score["ppq"] // 2)
    bar_ticks = score_length({**plan, "bars": 1}, score["ppq"])
    max_vocal_dur = max(step, bar_ticks)
    existing = {note.get("id") for note in track["notes"]}
    for note in notes:
        if not isinstance(note, dict) or not isinstance(note.get("id"), str) or note["id"] in existing:
            raise EditError("插入音符 ID 无效或重复。")
        _validate_note(note)
        if "vocal" in note and note["vocal"] is not None:
            if not is_vocal:
                raise EditError("只有人声轨道支持设置 vocal 调音参数。")
            validate_vocal_tuning(note["vocal"], error_cls=EditError)
        existing.add(note["id"])
        # Snap generated starts while keeping articulation and leaving existing notes alone.
        duration = note["duration"]
        if is_vocal and snap:
            duration = max(step, min(max_vocal_dur, duration))
        latest_start = score["length_ticks"] - duration
        if note["tick"] > latest_start:
            raise EditError("插入的音符超出工程长度。")
        tick = note["tick"]
        if snap:
            tick = min((tick + step // 2) // step, latest_start // step) * step
        if is_vocal and snap:
            duration = max(step, min(max_vocal_dur, duration, score["length_ticks"] - tick))
        track["notes"].append({**note, "tick": tick, "duration": duration})


def _edit_selected_notes(plan: dict, score: dict, operation: dict) -> None:
    kind = operation["type"]
    unexpected = operation.keys() - {"type", "track", "note_ids", "selection"} - BATCH_NOTE_FIELDS[kind]
    if unexpected:
        raise EditError(f"{kind} 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    track = _track(score, operation.get("track"))
    notes = _select_notes(plan, score, track, operation)
    if kind == "delete_notes":
        selected = {id(note) for note in notes}
        track["notes"] = [note for note in track["notes"] if id(note) not in selected]
        return
    if kind == "duplicate_notes":
        target = _track(score, operation.get("target_track", track["role"]))
        offset = _integer(operation.get("offset_ticks"), -score["length_ticks"], score["length_ticks"], "offset_ticks")
        if target is track and offset == 0:
            raise EditError("复制到原轨道时 offset_ticks 不能为 0。")
        _duplicate_notes(target, notes, offset)
        return
    if kind == "change_velocity":
        _change_velocity(notes, operation)
        return
    if kind == "set_vocal":
        _set_vocal(track, notes, operation)
        return

    if kind == "transpose_notes":
        amount = _integer(operation.get("semitones"), -24, 24, "semitones")
    elif kind == "move_notes":
        length = score["length_ticks"]
        amount = _integer(operation.get("offset_ticks"), -length, length, "offset_ticks")
    elif kind == "quantize_notes":
        amount = _integer(operation.get("grid_ticks"), 1, score["ppq"] * 4, "grid_ticks")
    else:  # scale_durations
        amount = _integer(operation.get("percent"), 1, 400, "percent")
    for note in notes:
        if kind == "transpose_notes":
            note["pitch"] += amount
        elif kind == "move_notes":
            note["tick"] += amount
        elif kind == "quantize_notes":
            note["tick"] = (note["tick"] + amount // 2) // amount * amount
        else:
            note["duration"] = max(1, (note["duration"] * amount + 50) // 100)
        _validate_note(note, limit_duration=False)


def _duplicate_notes(track: dict, notes: list[dict], offset: int) -> None:
    target = track["notes"]
    if len(target) + len(notes) > MAX_NOTES_PER_TRACK:
        raise EditError(f"复制后每轨最多支持 {MAX_NOTES_PER_TRACK} 个音符。")
    existing = {note.get("id") for note in target}
    index = 1
    for note in notes:
        while f"copy-{index}" in existing:
            index += 1
        duplicate = {**note, "id": f"copy-{index}", "tick": note["tick"] + offset}
        _validate_note(duplicate, limit_duration=False)
        target.append(duplicate)
        index += 1


def _set_vocal(track: dict, notes: list[dict], operation: dict) -> None:
    if (track.get("instrument") or track["role"]) != "vocal":
        raise EditError("只有人声轨道支持 set_vocal 操作。")
    has_lyrics = "lyrics" in operation and operation["lyrics"] is not None
    has_vocal = "vocal" in operation and operation["vocal"] is not None
    if not has_lyrics and not has_vocal:
        raise EditError("set_vocal 必须提供 lyrics 或 vocal 参数。")

    ordered = sorted(notes, key=lambda n: (n["tick"], n["pitch"]))
    if has_lyrics:
        lyrics = operation["lyrics"]
        if not isinstance(lyrics, list) or len(lyrics) > len(ordered) or any(not isinstance(item, str) for item in lyrics):
            raise EditError("lyrics 必须是长度不超过选中音符数的字符串列表。")
        for note, raw_lyric in zip(ordered, lyrics):
            token = raw_lyric.strip()
            if token in ("-", "ー"):
                continue
            _apply_note_lyric_token(note, raw_lyric)

    if has_vocal:
        patch = validate_vocal_tuning(operation["vocal"], error_cls=EditError)
        for note in ordered:
            merged = {**(note.get("vocal") or {}), **patch}
            note["vocal"] = validate_vocal_tuning(merged, error_cls=EditError)


def _change_velocity(notes: list[dict], operation: dict) -> None:
    modes = {"velocity", "delta", "ramp"} & operation.keys()
    if len(modes) != 1:
        raise EditError("力度调整必须指定 velocity、delta 或 ramp 中的一项。")
    if "velocity" in modes:
        value = _integer(operation["velocity"], 1, 127, "velocity")
        for note in notes:
            note["velocity"] = value
    elif "delta" in modes:
        delta = _integer(operation["delta"], -126, 126, "delta")
        for note in notes:
            note["velocity"] = max(1, min(127, note["velocity"] + delta))
    else:
        ramp = operation["ramp"]
        if not isinstance(ramp, list) or len(ramp) != 2:
            raise EditError("ramp 必须包含起始和结束力度。")
        start, end = (_integer(value, 1, 127, "ramp") for value in ramp)
        first = min(note["tick"] for note in notes)
        span = max(note["tick"] for note in notes) - first
        for note in notes:
            note["velocity"] = start if not span else start + round((end - start) * (note["tick"] - first) / span)


def _validate_note(note: dict, *, limit_duration: bool = True) -> None:
    if (
        not isinstance(note.get("id"), str) or re.search(r"[\x00-\x1f\x7f\ud800-\udfff]", note["id"])
        or type(note.get("pitch")) is not int or not 0 <= note["pitch"] <= 127
        or type(note.get("tick")) is not int or note["tick"] < 0
        or type(note.get("duration")) is not int or note["duration"] < 1
        or (limit_duration and note["duration"] > 3840)
        or type(note.get("velocity")) is not int or not 1 <= note["velocity"] <= 127
    ):
        raise EditError("音符必须包含有效的 id、pitch、tick、duration 和 velocity。")


VOCAL_RANGE_PRESETS: dict[str, tuple[int, int]] = {
    "female": (60, 79),   # C4 - G5
    "male": (43, 64),     # G2 - E4
    "soprano": (60, 81),  # C4 - A5
    "alto": (55, 74),     # G3 - D5
    "tenor": (48, 69),    # C3 - A4
    "bass": (40, 62),     # E2 - D4
}

HARMONY_INTERVALS: dict[str, tuple[str, int]] = {
    "third_up": ("diatonic", 2),
    "third_down": ("diatonic", -2),
    "fifth_up": ("diatonic", 4),
    "fifth_down": ("diatonic", -4),
    "octave_up": ("semitone", 12),
    "octave_down": ("semitone", -12),
}


def _track_instrument(track: dict) -> str:
    return track.get("instrument") or track["role"]


def _validate_track_name(name: object) -> str:
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100 or re.search(r"[\x00-\x1f\x7f\ud800-\udfff]", name):
        raise EditError("轨道名称必须是 1–100 字的有效文本。")
    return name.strip()


def _validate_track_channel_limits(score: dict) -> None:
    tracks = score.get("tracks", [])
    drums = sum(1 for track in tracks if _track_instrument(track) == "drums")
    pitched = len(tracks) - drums
    if drums > 1:
        raise EditError("最多只能包含 1 条鼓组轨道。")
    if pitched > len(PITCHED_CHANNELS):
        raise EditError(f"最多只能包含 {len(PITCHED_CHANNELS)} 条音高乐器轨道。")


def _next_track_role(plan: dict, preferred: str | None = None) -> str:
    existing = set(plan["tracks"])
    if preferred and preferred in TRACK_ROLES and preferred not in existing:
        return preferred
    index = 1
    while f"track-{index}" in existing:
        index += 1
    return f"track-{index}"


def _default_track_name(instrument: str) -> str:
    if instrument == "vocal":
        return "人声"
    spec = INSTRUMENTS.get(instrument)
    return spec[0] if spec else instrument


def _apply_note_lyric_token(note: dict, raw_lyric: str) -> None:
    token = raw_lyric.strip()
    if token == "":
        current = dict(note.get("vocal") or {})
        current.pop("lyric", None)
        current.pop("pinyin", None)
        if current:
            note["vocal"] = validate_vocal_tuning(current, error_cls=EditError)
        else:
            note.pop("vocal", None)
        return
    if token in ("-", "ー"):
        current = dict(note.get("vocal") or {})
        current["lyric"] = "-"
        current.pop("pinyin", None)
        note["vocal"] = validate_vocal_tuning(current, error_cls=EditError)
        return
    current = dict(note.get("vocal") or {})
    current["lyric"] = token
    current["pinyin"] = lyric_pinyin(token)
    note["vocal"] = validate_vocal_tuning(current, error_cls=EditError)


def _add_track(plan: dict, score: dict, operation: dict, *, composer=None, use_neural=None) -> dict:
    if not score:
        raise EditError("尚未生成乐谱，无法新增轨道。")
    unexpected = set(operation) - {"type", "instrument", "name", "index", "compose"}
    if unexpected:
        raise EditError(f"add_track 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    instrument = operation.get("instrument")
    if instrument not in (*TRACK_ROLES, "vocal"):
        raise EditError("add_track 的 instrument 无效。")
    name = _validate_track_name(operation["name"]) if "name" in operation and operation["name"] is not None else _default_track_name(instrument)
    compose = operation.get("compose", False)
    if type(compose) is not bool:
        raise EditError("compose 必须是布尔值。")

    tracks = score["tracks"]
    if "index" in operation and operation["index"] is not None:
        insert_at = _integer(operation["index"], 0, len(tracks), "index")
    else:
        insert_at = len(tracks)

    role = _next_track_role(plan, preferred=instrument if instrument in TRACK_ROLES else None)
    new_track: dict = {
        "role": role,
        "name": name,
        "notes": [],
        "instrument": instrument if (role != instrument or instrument == "vocal") else None,
        "muted": False,
    }
    if instrument == "vocal":
        new_track["voice_engine"] = "synth"
        new_track["root_pitch"] = 60

    tracks.insert(insert_at, new_track)
    plan["tracks"] = [t["role"] for t in tracks]
    _validate_track_channel_limits(score)

    if compose:
        if composer is not None:
            if use_neural is not None:
                use_neural()
            cond_vocal, bar_degrees = (False, None) if instrument == "vocal" else _vocal_condition_hints(plan, score, [role])
            score = composer.generate_tracks(
                plan,
                score,
                [role],
                allow_vocal_overwrite=(instrument == "vocal"),
                condition_on_vocal=cond_vocal,
                bar_degrees=bar_degrees,
            )
        else:
            arrange_role = "melody" if instrument == "vocal" else (role if role in TRACK_ROLES else instrument)
            if arrange_role in TRACK_ROLES:
                new_plan = MusicPlan(
                    plan["tempo"], plan["key"], plan["mode"], tuple(plan["meter"]),
                    plan["bars"], plan["style"], (arrange_role,), (),
                )
                generated = arrange(new_plan)
                if generated.tracks:
                    part = asdict(generated.tracks[0])
                    notes_out = part["notes"]
                    if instrument == "vocal":
                        bar_ticks = score_length({**plan, "bars": 1}, score["ppq"])
                        notes_out = normalize_ai_vocal_notes(
                            notes_out,
                            bar_ticks=bar_ticks,
                            length_ticks=score["length_ticks"],
                            ppq=score["ppq"],
                        )
                    for idx, note in enumerate(notes_out, start=1):
                        note["id"] = f"{role}-{idx}"
                    new_track["notes"] = notes_out
    return score


def _remove_track(plan: dict, score: dict, operation: dict) -> None:
    if not score:
        raise EditError("尚未生成乐谱，无法删除轨道。")
    unexpected = set(operation) - {"type", "track"}
    if unexpected:
        raise EditError(f"remove_track 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    target = _track(score, operation.get("track"))
    score["tracks"] = [t for t in score["tracks"] if t is not target]
    plan["tracks"] = [t["role"] for t in score["tracks"]]


def _clear_track(plan: dict, score: dict, operation: dict) -> None:
    if not score:
        raise EditError("尚未生成乐谱，无法清空轨道。")
    unexpected = set(operation) - {"type", "track", "bars"}
    if unexpected:
        raise EditError(f"clear_track 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    target = _track(score, operation.get("track"))
    if "bars" not in operation or operation["bars"] is None:
        target["notes"] = []
        return
    first, last = _range(operation["bars"], 1, plan["bars"], "bars")
    bar_ticks = score_length({**plan, "bars": 1}, score["ppq"])
    start_tick, end_tick = (first - 1) * bar_ticks, last * bar_ticks
    target["notes"] = [n for n in target["notes"] if not (start_tick <= n["tick"] < end_tick)]


def _rename_track(score: dict, operation: dict) -> None:
    if not score:
        raise EditError("尚未生成乐谱，无法重命名轨道。")
    unexpected = set(operation) - {"type", "track", "name"}
    if unexpected:
        raise EditError(f"rename_track 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    target = _track(score, operation.get("track"))
    target["name"] = _validate_track_name(operation.get("name"))


def _reorder_tracks(plan: dict, score: dict, operation: dict) -> None:
    if not score:
        raise EditError("尚未生成乐谱，无法调整轨道顺序。")
    unexpected = set(operation) - {"type", "order", "track", "index", "direction"}
    if unexpected:
        raise EditError(f"reorder_tracks 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    tracks = score["tracks"]
    if "order" in operation and operation["order"] is not None:
        order = operation["order"]
        if not isinstance(order, list) or len(order) != len(tracks):
            raise EditError("order 必须包含全部现有轨道。")
        ordered = [_track(score, ref) for ref in order]
        if len({id(t) for t in ordered}) != len(tracks):
            raise EditError("order 不能包含重复轨道。")
        score["tracks"] = ordered
        plan["tracks"] = [t["role"] for t in ordered]
        return

    target = _track(score, operation.get("track"))
    current_idx = tracks.index(target)
    if "index" in operation and operation["index"] is not None:
        new_idx = _integer(operation["index"], 0, len(tracks) - 1, "index")
    elif "direction" in operation and operation["direction"] is not None:
        direction = operation["direction"]
        if direction == "up":
            new_idx = max(0, current_idx - 1)
        elif direction == "down":
            new_idx = min(len(tracks) - 1, current_idx + 1)
        elif direction == "top":
            new_idx = 0
        elif direction == "bottom":
            new_idx = len(tracks) - 1
        else:
            raise EditError("direction 必须是 up、down、top 或 bottom。")
    else:
        raise EditError("reorder_tracks 必须指定 order、index 或 direction。")
    tracks.pop(current_idx)
    tracks.insert(new_idx, target)
    plan["tracks"] = [t["role"] for t in tracks]


def _set_track_mute(score: dict, operation: dict) -> None:
    if not score:
        raise EditError("尚未生成乐谱，无法修改静音状态。")
    unexpected = set(operation) - {"type", "track", "tracks", "muted"}
    if unexpected:
        raise EditError(f"set_track_mute 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    muted = operation.get("muted")
    if type(muted) is not bool:
        raise EditError("muted 必须是布尔值。")
    refs: list[object] = []
    if "track" in operation and operation["track"] is not None:
        refs.append(operation["track"])
    if "tracks" in operation and operation["tracks"] is not None:
        if not isinstance(operation["tracks"], list) or not operation["tracks"]:
            raise EditError("tracks 必须是非空轨道列表。")
        refs.extend(operation["tracks"])
    if not refs:
        raise EditError("set_track_mute 必须指定 track 或 tracks。")
    targets = [_track(score, ref) for ref in refs]
    for target in targets:
        target["muted"] = muted


def _solo_tracks(score: dict, operation: dict) -> None:
    if not score:
        raise EditError("尚未生成乐谱，无法设置独奏。")
    unexpected = set(operation) - {"type", "tracks"}
    if unexpected:
        raise EditError(f"solo_tracks 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    refs = operation.get("tracks")
    if not isinstance(refs, list):
        raise EditError("solo_tracks 的 tracks 必须是列表（空列表表示取消全部独奏）。")
    if not refs:
        for track in score["tracks"]:
            track["muted"] = False
        return
    targets = {id(_track(score, ref)) for ref in refs}
    for track in score["tracks"]:
        track["muted"] = id(track) not in targets


def _clone_track(plan: dict, score: dict, operation: dict) -> None:
    if not score:
        raise EditError("尚未生成乐谱，无法克隆轨道。")
    unexpected = set(operation) - {"type", "track", "name", "instrument", "transpose", "index"}
    if unexpected:
        raise EditError(f"clone_track 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    source = _track(score, operation.get("track"))
    instrument = operation.get("instrument")
    if instrument is None:
        instrument = _track_instrument(source)
    elif instrument not in (*TRACK_ROLES, "vocal"):
        raise EditError("clone_track 的 instrument 无效。")
    transpose = operation.get("transpose", 0)
    transpose = _integer(transpose, -24, 24, "transpose")
    name = _validate_track_name(operation["name"]) if "name" in operation and operation["name"] is not None else f"{source['name']} 副本"

    tracks = score["tracks"]
    source_idx = tracks.index(source)
    if "index" in operation and operation["index"] is not None:
        insert_at = _integer(operation["index"], 0, len(tracks), "index")
    else:
        insert_at = source_idx + 1

    new_role = _next_track_role(plan, preferred=instrument if instrument in TRACK_ROLES else None)
    cloned = deepcopy(source)
    cloned["role"] = new_role
    cloned["name"] = name
    cloned["instrument"] = instrument if (new_role != instrument or instrument == "vocal") else None
    cloned["muted"] = False
    if instrument != "vocal":
        cloned.pop("voice_engine", None)
        cloned.pop("voice_bank", None)
        cloned.pop("root_pitch", None)
        cloned.pop("vocal_style", None)

    for idx, note in enumerate(cloned["notes"], start=1):
        note["id"] = f"{new_role}-{idx}"
        if transpose != 0 and instrument != "drums":
            note["pitch"] = max(0, min(127, note["pitch"] + transpose))
        if instrument != "vocal":
            note.pop("vocal", None)
        _validate_note(note, limit_duration=False)

    tracks.insert(insert_at, cloned)
    plan["tracks"] = [t["role"] for t in tracks]
    _validate_track_channel_limits(score)
    if instrument == "vocal":
        validate_vocal(cloned)


def _set_voice_config(score: dict, operation: dict, *, voice_banks: list[dict] | None = None) -> None:
    if not score:
        raise EditError("尚未生成乐谱，无法设置人声配置。")
    unexpected = set(operation) - {"type", "track", "voice_engine", "voice_bank", "root_pitch"}
    if unexpected:
        raise EditError(f"set_voice_config 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    track = _track(score, operation.get("track"))
    if _track_instrument(track) != "vocal":
        raise EditError("只有人声轨道支持 set_voice_config 操作。")
    config_keys = {"voice_engine", "voice_bank", "root_pitch"} & set(operation)
    if not config_keys:
        raise EditError("set_voice_config 至少需要指定 voice_engine、voice_bank 或 root_pitch 中的一项。")

    explicit_engine = False
    if "voice_engine" in operation and operation["voice_engine"] is not None:
        engine = operation["voice_engine"]
        if engine not in ("diffsinger", "synth"):
            raise EditError("voice_engine 必须是 diffsinger 或 synth。")
        track["voice_engine"] = engine
        explicit_engine = True
        if engine == "synth":
            track["voice_bank"] = None

    if "voice_bank" in operation:
        bank_ref = operation["voice_bank"]
        if bank_ref is None or bank_ref == "":
            track["voice_bank"] = None
        elif not isinstance(bank_ref, str):
            raise EditError("voice_bank 必须是声库 ID 或名称。")
        else:
            matched = None
            if voice_banks:
                ref_lower = bank_ref.strip().lower()
                for bank in voice_banks:
                    if bank.get("id") == bank_ref.strip() or str(bank.get("name", "")).strip().lower() == ref_lower:
                        matched = bank
                        break
            if matched is not None:
                track["voice_bank"] = matched["id"]
                if not explicit_engine:
                    track["voice_engine"] = "diffsinger"
            else:
                track["voice_bank"] = bank_ref.strip()

    if "root_pitch" in operation and operation["root_pitch"] is not None:
        track["root_pitch"] = _integer(operation["root_pitch"], 0, 127, "root_pitch")

    try:
        validate_vocal(track)
    except ValueError as error:
        raise EditError(str(error)) from None


def _fill_lyrics(plan: dict, score: dict, operation: dict) -> None:
    if not score:
        raise EditError("尚未生成乐谱，无法填词。")
    unexpected = set(operation) - {"type", "track", "lyrics", "phrases", "bars", "phrase_indices", "auto_sustain", "clear"}
    if unexpected:
        raise EditError(f"fill_lyrics 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    track = _track(score, operation.get("track"))
    if _track_instrument(track) != "vocal":
        raise EditError("只有人声轨道支持 fill_lyrics 操作。")
    if not track["notes"]:
        raise EditError("人声轨道目前没有音符，无法填词。")

    auto_sustain = operation.get("auto_sustain", True)
    if type(auto_sustain) is not bool:
        raise EditError("auto_sustain 必须是布尔值。")
    clear_flag = operation.get("clear", False)
    if type(clear_flag) is not bool:
        raise EditError("clear 必须是布尔值。")

    long_threshold = int(score["ppq"] * 1.5)
    phrases = segment_vocal_phrases(track["notes"], plan["tempo"], score["ppq"])
    notes_by_id = {note["id"]: note for note in track["notes"]}

    def resolve_phrase_notes(phrase: dict) -> list[dict]:
        return [notes_by_id[n["id"]] for n in phrase["notes"] if n["id"] in notes_by_id]

    if clear_flag:
        target_notes = _filter_vocal_notes(plan, score, track, phrases, operation)
        for note in target_notes:
            _apply_note_lyric_token(note, "")
        return

    if "phrases" in operation and operation["phrases"] is not None:
        phrase_map = operation["phrases"]
        items: list[tuple[int, str | list[str]]] = []
        if isinstance(phrase_map, dict):
            for key, val in phrase_map.items():
                try:
                    p_idx = int(key)
                except (TypeError, ValueError):
                    raise EditError("phrases 的键必须是 1 开始的乐句序号。") from None
                if not isinstance(val, (str, list)):
                    raise EditError("phrases 的值必须是字符串或词元列表。")
                items.append((p_idx, val))
        elif isinstance(phrase_map, list):
            for entry in phrase_map:
                if not isinstance(entry, dict) or type(entry.get("phrase")) is not int:
                    raise EditError("phrases 列表项必须包含整数 phrase 和 text/tokens。")
                val = entry.get("tokens") if "tokens" in entry else entry.get("text")
                if not isinstance(val, (str, list)):
                    raise EditError("phrases 列表项必须包含 text 或 tokens。")
                items.append((entry["phrase"], val))
        else:
            raise EditError("phrases 必须是对象或列表。")
        if not items:
            raise EditError("phrases 不能为空。")
        for p_idx, val in items:
            if not 1 <= p_idx <= len(phrases):
                raise EditError(f"乐句序号超出范围（共 {len(phrases)} 句）：{p_idx}。")
            slot_notes = resolve_phrase_notes(phrases[p_idx - 1])
            aligned = align_lyric_tokens(val, slot_notes, auto_sustain=auto_sustain, long_threshold=long_threshold)
            for note, tok in zip(slot_notes, aligned):
                _apply_note_lyric_token(note, tok)
        return

    lyrics = operation.get("lyrics")
    if lyrics is None:
        raise EditError("fill_lyrics 必须提供 lyrics、phrases 或 clear: true。")

    if "bars" not in operation and "phrase_indices" not in operation:
        # Whole-track fill: if multiline string or list of phrase lines matching phrases count, align per phrase
        if isinstance(lyrics, str) and "\n" in lyrics.strip():
            lines = [line.strip() for line in lyrics.strip().splitlines() if line.strip()]
            if len(lines) == len(phrases):
                for phrase, line in zip(phrases, lines):
                    slot_notes = resolve_phrase_notes(phrase)
                    aligned = align_lyric_tokens(line, slot_notes, auto_sustain=auto_sustain, long_threshold=long_threshold)
                    for note, tok in zip(slot_notes, aligned):
                        _apply_note_lyric_token(note, tok)
                return
        if isinstance(lyrics, list) and len(lyrics) == len(phrases) and len(phrases) > 1 and any(len(str(x).strip()) > 1 for x in lyrics):
            for phrase, line in zip(phrases, lyrics):
                slot_notes = resolve_phrase_notes(phrase)
                aligned = align_lyric_tokens(str(line), slot_notes, auto_sustain=auto_sustain, long_threshold=long_threshold)
                for note, tok in zip(slot_notes, aligned):
                    _apply_note_lyric_token(note, tok)
            return

    target_notes = _filter_vocal_notes(plan, score, track, phrases, operation)
    if not target_notes:
        raise EditError("指定范围内没有人声音符。")
    if not isinstance(lyrics, (str, list)):
        raise EditError("lyrics 必须是字符串或字符串列表。")
    aligned = align_lyric_tokens(lyrics, target_notes, auto_sustain=auto_sustain, long_threshold=long_threshold)
    for note, tok in zip(target_notes, aligned):
        _apply_note_lyric_token(note, tok)


def _filter_vocal_notes(plan: dict, score: dict, track: dict, phrases: list[dict], operation: dict) -> list[dict]:
    notes_by_id = {note["id"]: note for note in track["notes"]}
    if "phrase_indices" in operation and operation["phrase_indices"] is not None:
        indices = operation["phrase_indices"]
        if not isinstance(indices, list) or not indices or any(type(i) is not int for i in indices):
            raise EditError("phrase_indices 必须是 1 开始的整数列表。")
        selected: list[dict] = []
        seen: set[str] = set()
        for idx in indices:
            if not 1 <= idx <= len(phrases):
                raise EditError(f"乐句序号超出范围（共 {len(phrases)} 句）：{idx}。")
            for n in phrases[idx - 1]["notes"]:
                if n["id"] in notes_by_id and n["id"] not in seen:
                    seen.add(n["id"])
                    selected.append(notes_by_id[n["id"]])
        return sorted(selected, key=lambda n: (n["tick"], n["pitch"]))
    if "bars" in operation and operation["bars"] is not None:
        first, last = _range(operation["bars"], 1, plan["bars"], "bars")
        bar_ticks = score_length({**plan, "bars": 1}, score["ppq"])
        start_tick, end_tick = (first - 1) * bar_ticks, last * bar_ticks
        return sorted(
            [n for n in track["notes"] if start_tick <= n["tick"] < end_tick],
            key=lambda n: (n["tick"], n["pitch"]),
        )
    return sorted(track["notes"], key=lambda n: (n["tick"], n["pitch"]))


def _harmonize_vocal(plan: dict, score: dict, operation: dict) -> None:
    if not score:
        raise EditError("尚未生成乐谱，无法生成人声和声。")
    unexpected = set(operation) - {"type", "track", "interval", "name", "velocity_scale"}
    if unexpected:
        raise EditError(f"harmonize_vocal 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    source = _track(score, operation.get("track"))
    if _track_instrument(source) != "vocal":
        raise EditError("只有人声轨道支持 harmonize_vocal 操作。")
    if not source["notes"]:
        raise EditError("源人声轨道没有音符，无法生成和声。")

    interval = operation.get("interval", "third_up")
    if isinstance(interval, str):
        if interval not in HARMONY_INTERVALS:
            raise EditError("interval 必须是 third_up、third_down、fifth_up、fifth_down、octave_up 或 octave_down。")
        mode_kind, steps = HARMONY_INTERVALS[interval]
    elif type(interval) is int and -7 <= interval <= 7 and interval != 0:
        mode_kind, steps = "diatonic", interval
    else:
        raise EditError("interval 无效。")

    vel_scale = operation.get("velocity_scale", 0.82)
    if type(vel_scale) not in (int, float) or not math.isfinite(vel_scale) or not 0.3 <= vel_scale <= 1.0:
        raise EditError("velocity_scale 必须在 0.3–1.0 之间。")

    name = _validate_track_name(operation["name"]) if "name" in operation and operation["name"] is not None else f"{source['name']} 和声"

    root = PITCHES[plan["key"][0]] + {"#": 1, "b": -1, "": 0}[plan["key"][1:]]
    scale = SCALES[plan["mode"]]
    scale_pitches = [p for p in range(128) if (p - root) % 12 in scale]

    tracks = score["tracks"]
    source_idx = tracks.index(source)
    new_role = _next_track_role(plan)
    harmony = deepcopy(source)
    harmony["role"] = new_role
    harmony["name"] = name
    harmony["instrument"] = "vocal"
    harmony["muted"] = False

    for idx, note in enumerate(harmony["notes"], start=1):
        note["id"] = f"{new_role}-{idx}"
        pitch = note["pitch"]
        if mode_kind == "semitone":
            note["pitch"] = max(0, min(127, pitch + steps))
        else:
            nearest_idx = min(range(len(scale_pitches)), key=lambda i: (abs(scale_pitches[i] - pitch), scale_pitches[i] > pitch))
            target_idx = max(0, min(len(scale_pitches) - 1, nearest_idx + steps))
            note["pitch"] = scale_pitches[target_idx]
        note["velocity"] = max(1, min(127, round(note["velocity"] * vel_scale)))
        _validate_note(note, limit_duration=False)

    tracks.insert(source_idx + 1, harmony)
    plan["tracks"] = [t["role"] for t in tracks]
    _validate_track_channel_limits(score)
    validate_vocal(harmony)


def _fit_vocal_range(plan: dict, score: dict, operation: dict) -> None:
    if not score:
        raise EditError("尚未生成乐谱，无法调整人声音域。")
    unexpected = set(operation) - {"type", "track", "min_pitch", "max_pitch", "preset", "mode", "bars"}
    if unexpected:
        raise EditError(f"fit_vocal_range 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    track = _track(score, operation.get("track"))
    if _track_instrument(track) != "vocal":
        raise EditError("只有人声轨道支持 fit_vocal_range 操作。")
    if not track["notes"]:
        raise EditError("人声轨道没有音符，无法调整音域。")

    preset = operation.get("preset")
    if preset is not None:
        if preset not in VOCAL_RANGE_PRESETS:
            raise EditError("preset 必须是 female、male、soprano、alto、tenor 或 bass。")
        default_low, default_high = VOCAL_RANGE_PRESETS[preset]
    else:
        default_low, default_high = VOCAL_RANGE_PRESETS["female"]

    low = _integer(operation.get("min_pitch", default_low), 24, 108, "min_pitch")
    high = _integer(operation.get("max_pitch", default_high), 24, 108, "max_pitch")
    if low + 7 > high:
        raise EditError("min_pitch 与 max_pitch 跨度过小（至少 7 个半音）。")

    mode = operation.get("mode", "track")
    if mode not in ("track", "phrase", "note"):
        raise EditError("mode 必须是 track、phrase 或 note。")

    phrases = segment_vocal_phrases(track["notes"], plan["tempo"], score["ppq"])
    target_notes = _filter_vocal_notes(plan, score, track, phrases, operation)
    if not target_notes:
        raise EditError("指定范围内没有人声音符。")

    def best_octave_shift(notes_group: list[dict]) -> int:
        mid = (low + high) / 2.0
        best_shift = 0
        best_score = None
        for shift in (-36, -24, -12, 0, 12, 24, 36):
            shifted = [n["pitch"] + shift for n in notes_group]
            if any(p < 0 or p > 127 for p in shifted):
                continue
            out_of_range = sum(1 for p in shifted if p < low or p > high)
            avg_dist = sum(abs(p - mid) for p in shifted) / len(shifted)
            candidate = (out_of_range, abs(shift), avg_dist)
            if best_score is None or candidate < best_score:
                best_score = candidate
                best_shift = shift
        return best_shift

    if mode == "track":
        shift = best_octave_shift(target_notes)
        for note in target_notes:
            note["pitch"] = max(0, min(127, note["pitch"] + shift))
    elif mode == "phrase":
        target_ids = {note["id"] for note in target_notes}
        notes_by_id = {note["id"]: note for note in track["notes"]}
        for phrase in phrases:
            group = [notes_by_id[n["id"]] for n in phrase["notes"] if n["id"] in target_ids]
            if not group:
                continue
            shift = best_octave_shift(group)
            for note in group:
                note["pitch"] = max(0, min(127, note["pitch"] + shift))
    else:
        for note in target_notes:
            pitch = note["pitch"]
            while pitch < low and pitch + 12 <= 127:
                pitch += 12
            while pitch > high and pitch - 12 >= 0:
                pitch -= 12
            note["pitch"] = max(0, min(127, pitch))


def _shape_vocal_expression(plan: dict, score: dict, operation: dict) -> None:
    if not score:
        raise EditError("尚未生成乐谱，无法塑形人声表情。")
    unexpected = set(operation) - {"type", "track", "bars", "preset", "scoop", "fall", "vibrato", "breath_gap"}
    if unexpected:
        raise EditError(f"shape_vocal_expression 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    track = _track(score, operation.get("track"))
    if _track_instrument(track) != "vocal":
        raise EditError("只有人声轨道支持 shape_vocal_expression 操作。")
    if not track["notes"]:
        raise EditError("人声轨道没有音符，无法塑形表情。")

    ppq = score["ppq"]
    preset = operation.get("preset")
    if preset is not None and preset not in ("pop_expressive", "ballad", "clean"):
        raise EditError("preset 必须是 pop_expressive、ballad 或 clean。")

    scoop_cents: int | None = None
    fall_cents: int | None = None
    vibrato_cfg: tuple[float, float] | None = None
    breath_ticks: int | None = None
    reset_clean = preset == "clean"

    if preset == "pop_expressive":
        scoop_cents, fall_cents, vibrato_cfg, breath_ticks = -140, -120, (26.0, 5.2), ppq // 4
    elif preset == "ballad":
        scoop_cents, fall_cents, vibrato_cfg, breath_ticks = -180, -160, (34.0, 4.8), ppq // 3

    if "scoop" in operation and operation["scoop"] is not None:
        raw = operation["scoop"]
        if type(raw) is bool:
            scoop_cents = -150 if raw else None
        elif type(raw) is int and -1200 <= raw <= 1200:
            scoop_cents = raw
        else:
            raise EditError("scoop 必须是布尔值或 -1200..1200 的整数音分。")

    if "fall" in operation and operation["fall"] is not None:
        raw = operation["fall"]
        if type(raw) is bool:
            fall_cents = -150 if raw else None
        elif type(raw) is int and -1200 <= raw <= 1200:
            fall_cents = raw
        else:
            raise EditError("fall 必须是布尔值或 -1200..1200 的整数音分。")

    if "vibrato" in operation and operation["vibrato"] is not None:
        raw = operation["vibrato"]
        if type(raw) is bool:
            vibrato_cfg = (28.0, 5.2) if raw else (0.0, 0.0)
        elif isinstance(raw, dict):
            depth = raw.get("depth", 28.0)
            rate = raw.get("rate", 5.2)
            if type(depth) not in (int, float) or not 0 <= depth <= 200 or type(rate) not in (int, float) or not 0 <= rate <= 12:
                raise EditError("vibrato 的 depth (0–200) 或 rate (0–12) 无效。")
            vibrato_cfg = (float(depth), float(rate))
        else:
            raise EditError("vibrato 必须是布尔值或包含 depth/rate 的对象。")

    if "breath_gap" in operation and operation["breath_gap"] is not None:
        raw = operation["breath_gap"]
        if type(raw) is bool:
            breath_ticks = (ppq // 4) if raw else None
        elif type(raw) is int and 0 <= raw <= ppq:
            breath_ticks = raw
        else:
            raise EditError(f"breath_gap 必须是布尔值或 0–{ppq} 的整数刻度。")

    if not reset_clean and scoop_cents is None and fall_cents is None and vibrato_cfg is None and breath_ticks is None:
        raise EditError("shape_vocal_expression 必须提供 preset 或 scoop/fall/vibrato/breath_gap 中的至少一项。")

    phrases = segment_vocal_phrases(track["notes"], plan["tempo"], ppq)
    target_notes = _filter_vocal_notes(plan, score, track, phrases, operation)
    if not target_notes:
        raise EditError("指定范围内没有人声音符。")
    target_ids = {note["id"] for note in target_notes}
    notes_by_id = {note["id"]: note for note in track["notes"]}

    if reset_clean:
        for note in target_notes:
            current = dict(note.get("vocal") or {})
            current.pop("pitch_envelope", None)
            current["vibrato_depth"] = 0
            current["vibrato_rate"] = 0
            current["glide_in"] = 0
            current["glide_out"] = 0
            note["vocal"] = validate_vocal_tuning(current, error_cls=EditError)
        return

    phrase_first_ids: set[str] = set()
    phrase_last_ids: set[str] = set()
    for p_idx, phrase in enumerate(phrases):
        p_notes = [notes_by_id[n["id"]] for n in phrase["notes"] if n["id"] in target_ids]
        if not p_notes:
            continue
        phrase_first_ids.add(p_notes[0]["id"])
        phrase_last_ids.add(p_notes[-1]["id"])
        if breath_ticks and p_idx + 1 < len(phrases):
            last_note = p_notes[-1]
            next_start = phrases[p_idx + 1]["start_tick"]
            current_gap = next_start - (last_note["tick"] + last_note["duration"])
            if current_gap < breath_ticks:
                min_dur = max(60, ppq // 4)
                trim = breath_ticks - current_gap
                last_note["duration"] = max(min_dur, last_note["duration"] - trim)

    for note in target_notes:
        current = dict(note.get("vocal") or {})
        env = list(current.get("pitch_envelope") or [0] * PITCH_ENVELOPE_SIZE)
        env_changed = False

        if scoop_cents is not None and note["id"] in phrase_first_ids:
            for i in range(13):
                val = round(scoop_cents * 0.5 * (1.0 + math.cos(math.pi * i / 12.0)))
                env[i] = max(-1200, min(1200, val))
            env_changed = True

        if fall_cents is not None and note["id"] in phrase_last_ids:
            for i in range(52, PITCH_ENVELOPE_SIZE):
                val = round(fall_cents * 0.5 * (1.0 - math.cos(math.pi * (i - 52) / 12.0)))
                env[i] = max(-1200, min(1200, val))
            env_changed = True

        if env_changed:
            current["pitch_envelope"] = env

        if vibrato_cfg is not None:
            depth, rate = vibrato_cfg
            if depth == 0 or note["duration"] >= ppq or note["id"] in phrase_last_ids:
                current["vibrato_depth"] = depth
                current["vibrato_rate"] = rate

        if current:
            note["vocal"] = validate_vocal_tuning(current, error_cls=EditError)


def _draw_pitch_envelope(plan: dict, score: dict, operation: dict) -> None:
    if not score:
        raise EditError("尚未生成乐谱，无法绘制人声音高包络。")
    unexpected = set(operation) - {
        "type", "track", "bars", "phrase_indices", "note_ids",
        "style", "intensity", "anchors", "notes_anchors", "reset_scalars",
    }
    if unexpected:
        raise EditError(f"draw_pitch_envelope 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    track = _track(score, operation.get("track"))
    if _track_instrument(track) != "vocal":
        raise EditError("只有人声轨道支持 draw_pitch_envelope 操作。")
    if not track["notes"]:
        raise EditError("人声轨道没有音符，无法绘制音高包络。")

    style = operation.get("style", "natural")
    if not isinstance(style, str) or style not in CONTOUR_STYLES:
        raise EditError(f"style 必须是 {', '.join(CONTOUR_STYLES)} 之一。")

    intensity = operation.get("intensity", 1.0)
    if type(intensity) not in (int, float) or not math.isfinite(intensity) or not 0.1 <= float(intensity) <= 2.0:
        raise EditError("intensity 必须在 0.1–2.0 之间。")

    reset_scalars = operation.get("reset_scalars", True)
    if type(reset_scalars) is not bool:
        raise EditError("reset_scalars 必须是布尔值。")

    shared_anchors = operation.get("anchors")
    if shared_anchors is not None:
        validate_anchors(shared_anchors, error_cls=EditError)

    raw_notes_anchors = operation.get("notes_anchors")
    notes_anchors: dict[str, object] | None = None
    if raw_notes_anchors is not None:
        if not isinstance(raw_notes_anchors, dict):
            raise EditError("notes_anchors 必须是映射 note_id 到锚点列表的对象。")
        notes_anchors = {}
        for nid, pts in raw_notes_anchors.items():
            validate_anchors(pts, error_cls=EditError)
            notes_anchors[str(nid)] = pts

    phrases = segment_vocal_phrases(track["notes"], plan["tempo"], score["ppq"])
    if "note_ids" in operation and operation["note_ids"] is not None:
        raw_ids = operation["note_ids"]
        if not isinstance(raw_ids, list) or not raw_ids or any(not isinstance(nid, str) or not nid for nid in raw_ids):
            raise EditError("note_ids 必须是非空字符串列表。")
        requested = set(raw_ids)
        target_notes = sorted(
            [n for n in track["notes"] if n["id"] in requested],
            key=lambda n: (n["tick"], n["pitch"]),
        )
        if len(target_notes) != len(requested):
            raise EditError("note_ids 包含当前轨道不存在的音符。")
    else:
        target_notes = _filter_vocal_notes(plan, score, track, phrases, operation)
    if not target_notes:
        raise EditError("指定范围内没有人声音符。")

    target_ids = {note["id"] for note in target_notes}
    envelopes = generate_track_pitch_envelopes(
        track["notes"],
        target_ids=target_ids,
        style=style,
        intensity=float(intensity),
        tempo=plan["tempo"],
        ppq=score["ppq"],
        shared_anchors=shared_anchors,
        notes_anchors=notes_anchors,
        error_cls=EditError,
    )

    for note in target_notes:
        current = dict(note.get("vocal") or {})
        if style == "clean":
            current.pop("pitch_envelope", None)
        else:
            current["pitch_envelope"] = envelopes[note["id"]]
        if reset_scalars:
            current["glide_in"] = 0
            current["glide_out"] = 0
            current["vibrato_depth"] = 0
            current["vibrato_rate"] = 0
        note["vocal"] = validate_vocal_tuning(current, error_cls=EditError)


def _key_pitch_class(key: str) -> int:
    return (PITCHES[key[0]] + {"#": 1, "b": -1, "": 0}[key[1:]]) % 12


def _set_track_mix(score: dict, operation: dict) -> None:
    unexpected = set(operation) - {"type", "track", "tracks", "volume", "volume_delta", "pan"}
    if unexpected:
        raise EditError(f"set_track_mix 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    if "volume" in operation and "volume_delta" in operation:
        raise EditError("set_track_mix 不能同时提供 volume 和 volume_delta。")
    if not any(field in operation for field in ("volume", "volume_delta", "pan")):
        raise EditError("set_track_mix 必须提供 volume、volume_delta 或 pan。")
    if "tracks" in operation:
        roles = operation["tracks"]
        if not isinstance(roles, list) or not roles:
            raise EditError("tracks 必须是非空轨道列表。")
        targets = [_track(score, role) for role in roles]
    else:
        targets = [_track(score, operation.get("track"))]
    volume = _integer(operation["volume"], 0, 150, "volume") if "volume" in operation else None
    delta = _integer(operation["volume_delta"], -150, 150, "volume_delta") if "volume_delta" in operation else None
    pan = _integer(operation["pan"], -100, 100, "pan") if "pan" in operation else None
    for track in targets:
        if volume is not None:
            track["volume"] = volume
        elif delta is not None:
            base = track.get("volume") if type(track.get("volume")) is int else 100
            track["volume"] = max(0, min(150, base + delta))
        if pan is not None:
            track["pan"] = pan


def _transpose_project(plan: dict, score: dict, operation: dict) -> None:
    unexpected = set(operation) - {"type", "semitones", "key", "mode", "direction", "keep_range"}
    if unexpected:
        raise EditError(f"transpose_project 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    mode = operation.get("mode", plan["mode"])
    if mode not in ("major", "minor"):
        raise EditError("mode 必须是 major 或 minor。")
    keep_range = operation.get("keep_range", True)
    if type(keep_range) is not bool:
        raise EditError("keep_range 必须是布尔值。")
    direction = operation.get("direction")
    if direction is not None and direction not in ("up", "down"):
        raise EditError("direction 必须是 up 或 down。")

    if "key" in operation:
        new_key = operation["key"]
        if not isinstance(new_key, str) or new_key not in KEY_SIGNATURES[mode]:
            raise EditError("目标调号无效。")
        if "semitones" in operation:
            semitones = _integer(operation["semitones"], -12, 12, "semitones")
        else:
            raw_diff = (_key_pitch_class(new_key) - _key_pitch_class(plan["key"])) % 12
            if direction == "up":
                semitones = raw_diff
            elif direction == "down":
                semitones = raw_diff - 12 if raw_diff > 0 else 0
            else:
                semitones = raw_diff if raw_diff <= 6 else raw_diff - 12
    elif "semitones" in operation:
        semitones = _integer(operation["semitones"], -12, 12, "semitones")
        new_pc = (_key_pitch_class(plan["key"]) + semitones) % 12
        palette = MAJOR_KEYS if mode == "major" else MINOR_KEYS
        new_key = palette[new_pc]
    else:
        raise EditError("transpose_project 必须提供 key 或 semitones。")

    plan["key"] = new_key
    plan["mode"] = mode
    if semitones == 0:
        return
    for track in score.get("tracks", []):
        if _track_instrument(track) == "drums":
            continue
        for note in track.get("notes", []):
            pitch = note["pitch"] + semitones
            if keep_range:
                while pitch < 24 and pitch + 12 <= 108:
                    pitch += 12
                while pitch > 108 and pitch - 12 >= 24:
                    pitch -= 12
            note["pitch"] = max(0, min(127, pitch))


def _copy_bars(plan: dict, score: dict, operation: dict) -> None:
    unexpected = set(operation) - {"type", "source_bars", "target_bar", "tracks", "mode"}
    if unexpected:
        raise EditError(f"copy_bars 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    start_bar, end_bar = _range(operation.get("source_bars"), 1, plan["bars"], "source_bars")
    span = end_bar - start_bar + 1
    target_bar = _integer(operation.get("target_bar"), 1, 32, "target_bar")
    needed_bars = target_bar + span - 1
    if needed_bars > 32:
        raise EditError("复制后工程总小节数不能超过 32。")
    mode = operation.get("mode", "replace")
    if mode not in ("replace", "merge"):
        raise EditError("mode 必须是 replace 或 merge。")
    if "tracks" in operation:
        roles = operation["tracks"]
        if not isinstance(roles, list) or not roles:
            raise EditError("tracks 必须是非空轨道列表。")
        seen: set[int] = set()
        targets = []
        for role in roles:
            track = _track(score, role)
            if id(track) not in seen:
                seen.add(id(track))
                targets.append(track)
    else:
        targets = list(score.get("tracks", []))

    bar_ticks = score_length({**plan, "bars": 1}, score["ppq"])
    src_start = (start_bar - 1) * bar_ticks
    src_end = end_bar * bar_ticks
    dst_start = (target_bar - 1) * bar_ticks
    dst_end = needed_bars * bar_ticks
    offset = dst_start - src_start

    if needed_bars > plan["bars"]:
        plan["bars"] = needed_bars
        score["length_ticks"] = score_length(plan, score["ppq"])

    for track in targets:
        source_notes = [deepcopy(n) for n in track["notes"] if src_start <= n["tick"] < src_end]
        if mode == "replace":
            track["notes"] = [n for n in track["notes"] if not (dst_start <= n["tick"] < dst_end)]
        if len(track["notes"]) + len(source_notes) > MAX_NOTES_PER_TRACK:
            raise EditError(f"复制后每轨最多支持 {MAX_NOTES_PER_TRACK} 个音符。")
        existing_ids = {n["id"] for n in track["notes"]}
        idx = 1
        for note in source_notes:
            new_tick = note["tick"] + offset
            max_dur = max(1, dst_end - new_tick)
            note["tick"] = new_tick
            note["duration"] = min(note["duration"], max_dur)
            while f"{track['role']}-copy-{idx}" in existing_ids:
                idx += 1
            note["id"] = f"{track['role']}-copy-{idx}"
            existing_ids.add(note["id"])
            track["notes"].append(note)
        track["notes"].sort(key=lambda n: (n["tick"], n["pitch"], n["id"]))


def _insert_bars(plan: dict, score: dict, operation: dict) -> None:
    unexpected = set(operation) - {"type", "at_bar", "count"}
    if unexpected:
        raise EditError(f"insert_bars 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    at_bar = _integer(operation.get("at_bar"), 1, plan["bars"] + 1, "at_bar")
    count = _integer(operation.get("count"), 1, 16, "count")
    if plan["bars"] + count > 32:
        raise EditError("插入后工程总小节数不能超过 32。")
    bar_ticks = score_length({**plan, "bars": 1}, score["ppq"])
    insert_tick = (at_bar - 1) * bar_ticks
    shift = count * bar_ticks
    for track in score.get("tracks", []):
        for note in track.get("notes", []):
            if note["tick"] >= insert_tick:
                note["tick"] += shift
            elif note["tick"] + note["duration"] > insert_tick:
                note["duration"] = max(1, insert_tick - note["tick"])
    plan["bars"] += count
    score["length_ticks"] = score_length(plan, score["ppq"])


def _delete_bars(plan: dict, score: dict, operation: dict) -> None:
    unexpected = set(operation) - {"type", "bars"}
    if unexpected:
        raise EditError(f"delete_bars 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    start_bar, end_bar = _range(operation.get("bars"), 1, plan["bars"], "bars")
    span = end_bar - start_bar + 1
    if plan["bars"] - span < 1:
        raise EditError("删除小节后工程至少需要保留 1 个小节。")
    bar_ticks = score_length({**plan, "bars": 1}, score["ppq"])
    del_start = (start_bar - 1) * bar_ticks
    del_end = end_bar * bar_ticks
    shift = span * bar_ticks
    for track in score.get("tracks", []):
        kept = []
        for note in track.get("notes", []):
            if del_start <= note["tick"] < del_end:
                continue
            if note["tick"] >= del_end:
                note["tick"] -= shift
            elif note["tick"] + note["duration"] > del_start:
                note["duration"] = max(1, del_start - note["tick"])
            kept.append(note)
        track["notes"] = kept
    plan["bars"] -= span
    score["length_ticks"] = score_length(plan, score["ppq"])


def _select_notes_or_all(plan: dict, score: dict, track: dict, operation: dict) -> list[dict]:
    if "note_ids" not in operation and "selection" not in operation:
        if not track["notes"]:
            raise EditError("目标轨道没有可处理的音符。")
        return list(track["notes"])
    return _select_notes(plan, score, track, operation)


def _group_chord_clusters(notes: list[dict], tolerance: int = 15) -> list[list[dict]]:
    ordered = sorted(notes, key=lambda n: (n["tick"], n["pitch"], n["id"]))
    clusters: list[list[dict]] = []
    for note in ordered:
        if clusters and abs(note["tick"] - clusters[-1][0]["tick"]) <= tolerance:
            clusters[-1].append(note)
        else:
            clusters.append([note])
    return clusters


def _arpeggiate_notes(plan: dict, score: dict, operation: dict) -> None:
    unexpected = set(operation) - {"type", "track", "note_ids", "selection", "pattern", "step_ticks", "fill_chord"}
    if unexpected:
        raise EditError(f"arpeggiate_notes 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    track = _track(score, operation.get("track"))
    if _track_instrument(track) in ("drums", "vocal"):
        raise EditError("arpeggiate_notes 仅适用于非人声的旋律/和声乐器轨道。")
    pattern = operation.get("pattern", "up")
    if pattern not in ("up", "down", "up_down"):
        raise EditError("pattern 必须是 up、down 或 up_down。")
    step_ticks = _integer(operation.get("step_ticks", score["ppq"] // 2), 30, score["ppq"] * 2, "step_ticks")
    fill_chord = operation.get("fill_chord", True)
    if type(fill_chord) is not bool:
        raise EditError("fill_chord 必须是布尔值。")

    notes = _select_notes_or_all(plan, score, track, operation)
    clusters = _group_chord_clusters(notes)
    chord_clusters = [c for c in clusters if len(c) >= 2]
    if not chord_clusters:
        return
    replace_ids = {id(n) for c in chord_clusters for n in c}
    remaining = [n for n in track["notes"] if id(n) not in replace_ids]
    existing_ids = {n["id"] for n in remaining}
    idx = 1
    generated: list[dict] = []
    for cluster in chord_clusters:
        by_pitch = sorted(cluster, key=lambda n: n["pitch"])
        if pattern == "down":
            seq = list(reversed(by_pitch))
        elif pattern == "up_down" and len(by_pitch) >= 3:
            seq = by_pitch + list(reversed(by_pitch[1:-1]))
        else:
            seq = by_pitch
        chord_start = min(n["tick"] for n in cluster)
        chord_end = min(score["length_ticks"], max(n["tick"] + n["duration"] for n in cluster))
        cur_tick = chord_start
        step_i = 0
        while cur_tick < chord_end:
            if not fill_chord and step_i >= len(seq):
                break
            src = seq[step_i % len(seq)]
            dur = min(step_ticks, chord_end - cur_tick)
            while f"{track['role']}-arp-{idx}" in existing_ids:
                idx += 1
            note_id = f"{track['role']}-arp-{idx}"
            existing_ids.add(note_id)
            generated.append({
                "id": note_id,
                "pitch": src["pitch"],
                "tick": cur_tick,
                "duration": max(1, dur),
                "velocity": src["velocity"],
            })
            cur_tick += step_ticks
            step_i += 1
    if len(remaining) + len(generated) > MAX_NOTES_PER_TRACK:
        raise EditError(f"琶音展开后每轨最多支持 {MAX_NOTES_PER_TRACK} 个音符。")
    track["notes"] = sorted(remaining + generated, key=lambda n: (n["tick"], n["pitch"], n["id"]))


def _strum_notes(plan: dict, score: dict, operation: dict) -> None:
    unexpected = set(operation) - {"type", "track", "note_ids", "selection", "spread_ticks", "direction"}
    if unexpected:
        raise EditError(f"strum_notes 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    track = _track(score, operation.get("track"))
    if _track_instrument(track) in ("drums", "vocal"):
        raise EditError("strum_notes 仅适用于非人声的旋律/和声乐器轨道。")
    spread_ticks = _integer(operation.get("spread_ticks", 24), 5, 120, "spread_ticks")
    direction = operation.get("direction", "down")
    if direction not in ("down", "up", "alternate"):
        raise EditError("direction 必须是 down、up 或 alternate。")

    notes = _select_notes_or_all(plan, score, track, operation)
    clusters = [c for c in _group_chord_clusters(notes) if len(c) >= 2]
    for c_idx, cluster in enumerate(clusters):
        going_up = (direction == "up") or (direction == "alternate" and c_idx % 2 == 1)
        ordered = sorted(cluster, key=lambda n: n["pitch"], reverse=going_up)
        for i, note in enumerate(ordered):
            max_shift = min(max(0, note["duration"] - 30), max(0, score["length_ticks"] - note["tick"] - 30))
            shift = min(i * spread_ticks, max_shift)
            note["tick"] += shift
            note["duration"] = max(30, note["duration"] - shift)


def _humanize_notes(plan: dict, score: dict, operation: dict) -> None:
    unexpected = set(operation) - {"type", "track", "note_ids", "selection", "timing_ticks", "velocity_range", "swing", "seed"}
    if unexpected:
        raise EditError(f"humanize_notes 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    track = _track(score, operation.get("track"))
    timing_ticks = _integer(operation.get("timing_ticks", 12), 0, 60, "timing_ticks")
    velocity_range = _integer(operation.get("velocity_range", 10), 0, 30, "velocity_range")
    swing = _integer(operation.get("swing", 0), 0, 100, "swing")
    notes = _select_notes_or_all(plan, score, track, operation)
    seed_raw = operation.get("seed")
    seed = (sum(ord(ch) for ch in track["role"]) * 31 + len(notes)) if seed_raw is None else _integer(seed_raw, 0, 2**31 - 1, "seed")
    rng = random.Random(seed)
    ppq = score["ppq"]
    eighth = ppq // 2
    length = score["length_ticks"]
    for note in sorted(notes, key=lambda n: (n["tick"], n["pitch"], n["id"])):
        swing_shift = 0
        if swing > 0 and eighth > 0 and (note["tick"] % ppq) == eighth:
            swing_shift = round((ppq / 6.0) * (swing / 100.0))
        jitter = rng.randint(-timing_ticks, timing_ticks) if timing_ticks > 0 else 0
        new_tick = max(0, note["tick"] + swing_shift + jitter)
        new_tick = min(new_tick, max(0, length - note["duration"]))
        note["tick"] = new_tick
        if velocity_range > 0:
            note["velocity"] = max(1, min(127, note["velocity"] + rng.randint(-velocity_range, velocity_range)))


def _articulate_notes(plan: dict, score: dict, operation: dict) -> None:
    unexpected = set(operation) - {"type", "track", "note_ids", "selection", "style", "amount"}
    if unexpected:
        raise EditError(f"articulate_notes 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    track = _track(score, operation.get("track"))
    style = operation.get("style", "legato")
    if style not in ("legato", "staccato"):
        raise EditError("style 必须是 legato 或 staccato。")
    default_amount = 50 if style == "staccato" else 100
    amount = _integer(operation.get("amount", default_amount), 10, 100, "amount")
    notes = _select_notes_or_all(plan, score, track, operation)
    if style == "staccato":
        for note in notes:
            note["duration"] = max(30, round(note["duration"] * amount / 100.0))
        return
    clusters = _group_chord_clusters(notes)
    max_gap = score["ppq"] * 2
    length = score["length_ticks"]
    for idx in range(len(clusters) - 1):
        next_tick = clusters[idx + 1][0]["tick"]
        for note in clusters[idx]:
            gap = next_tick - (note["tick"] + note["duration"])
            if 0 < gap <= max_gap:
                extend = round(gap * amount / 100.0)
                note["duration"] = min(length - note["tick"], note["duration"] + extend)


def _resolve_voice_bank_id(bank_ref: object, voice_banks: list[dict] | None) -> str | None:
    if bank_ref is None or bank_ref == "":
        return None
    if not isinstance(bank_ref, str):
        raise EditError("voice_bank 必须是声库 ID 或名称。")
    cleaned = bank_ref.strip()
    if voice_banks:
        ref_lower = cleaned.lower()
        for bank in voice_banks:
            if bank.get("id") == cleaned or str(bank.get("name", "")).strip().lower() == ref_lower:
                return bank["id"]
    return cleaned


def _compose_vocal_from_lyrics_op(
    plan: dict,
    score: dict,
    operation: dict,
    *,
    planner=None,
    voice_banks: list[dict] | None = None,
    lyrics_draft: dict | None = None,
) -> tuple[dict, dict]:
    allowed = {
        "type", "lyrics", "use_draft", "tempo", "key", "mode", "meter",
        "style", "vocal_range", "feel", "voice_bank", "track", "compose_mode", "hint",
    }
    unexpected = set(operation) - allowed
    if unexpected:
        raise EditError(f"compose_vocal_from_lyrics 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    use_draft = operation.get("use_draft", True)
    if type(use_draft) is not bool:
        raise EditError("use_draft 必须是布尔值。")
    raw_lyrics = operation.get("lyrics")
    if isinstance(raw_lyrics, str) and raw_lyrics.strip():
        lyrics_text = raw_lyrics
    elif use_draft and isinstance(lyrics_draft, dict) and str(lyrics_draft.get("raw_text") or "").strip():
        lyrics_text = str(lyrics_draft["raw_text"])
    else:
        raise EditError("缺少歌词内容：请先在词稿中填写歌词，或在指令中提供歌词。")

    target_track_role = None
    if operation.get("track") is not None and score:
        target_track_role = _track(score, operation.get("track"))["role"]
    voice_bank = _resolve_voice_bank_id(operation.get("voice_bank"), voice_banks) if "voice_bank" in operation else None
    try:
        result = compose_vocal_from_lyrics(
            lyrics_text,
            plan=plan if score else None,
            existing_score=score if score else None,
            planner=planner,
            compose_mode=str(operation.get("compose_mode") or "ai"),
            tempo=operation.get("tempo"),
            key=operation.get("key"),
            scale_mode=operation.get("mode"),
            meter=operation.get("meter"),
            style=operation.get("style"),
            vocal_range=str(operation.get("vocal_range") or "female"),
            feel=str(operation.get("feel") or "lyrical"),
            voice_bank=voice_bank,
            target_track_role=target_track_role,
            hint=str(operation.get("hint") or ""),
        )
    except ValueError as error:
        raise EditError(str(error)) from None
    return result["plan"], result["score"]


def _vocal_condition_hints(
    plan: dict,
    score: dict,
    target_roles: list[str],
) -> tuple[bool, list[int] | None]:
    """Return (condition_on_vocal, bar_degrees) when generating accompaniment alongside an active vocal track."""
    target_set = set(target_roles)
    tracks_by_role = {t["role"]: t for t in score.get("tracks", [])}
    if any(
        (tracks_by_role[r].get("instrument") or r) == "vocal"
        for r in target_set
        if r in tracks_by_role
    ):
        return False, None
    active_vocal = next(
        (
            t for t in score.get("tracks", [])
            if (t.get("instrument") or t["role"]) == "vocal"
            and not t.get("muted", False)
            and t.get("notes")
        ),
        None,
    )
    if active_vocal is None:
        return False, None
    chords = infer_vocal_chords(plan, active_vocal["notes"], ppq=int(score.get("ppq", PPQ)))
    return True, chords["degrees"]


def _arrange_for_vocal_op(
    plan: dict,
    score: dict,
    operation: dict,
    *,
    composer=None,
    planner=None,
    lyrics_draft: dict | None = None,
) -> tuple[dict, dict]:
    if not score:
        raise EditError("尚未生成乐谱或人声轨，无法围绕人声编曲。")
    unexpected = set(operation) - {"type", "prompt", "vocal_track", "tracks", "replace_existing"}
    if unexpected:
        raise EditError(f"arrange_for_vocal 包含不支持的字段：{', '.join(sorted(unexpected))}。")
    prompt = operation.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise EditError("arrange_for_vocal 必须提供非空的编曲风格提示词 prompt。")
    replace_existing = operation.get("replace_existing", True)
    if type(replace_existing) is not bool:
        raise EditError("replace_existing 必须是布尔值。")
    tracks_override = operation.get("tracks")
    if tracks_override is not None and (
        not isinstance(tracks_override, list) or any(not isinstance(item, str) for item in tracks_override)
    ):
        raise EditError("tracks 必须是乐器 ID 字符串列表。")
    vocal_role = None
    if operation.get("vocal_track") is not None:
        vocal_role = _track(score, operation.get("vocal_track"))["role"]
    try:
        result = arrange_from_vocal(
            plan,
            score,
            prompt=prompt,
            vocal_track_role=vocal_role,
            tracks_override=tracks_override,
            replace_existing_accompaniment=replace_existing,
            lyrics_draft=lyrics_draft,
            planner=planner,
            composer=composer,
        )
    except ValueError as error:
        raise EditError(str(error)) from None
    return result["plan"], result["score"]
