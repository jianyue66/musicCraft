"""Validate and apply the small edit language returned by the music model."""

import re
from copy import deepcopy
from dataclasses import asdict

from .midi import PITCHED_CHANNELS, PPQ, arrange
from .planner import KEY_SIGNATURES, METERS, STYLES, TRACK_ROLES, MusicPlan
from .voice import validate_vocal

MAX_OPERATIONS = 100
MAX_NOTES_PER_TRACK = 4096
BATCH_NOTE_FIELDS = {
    "delete_notes": set(),
    "transpose_notes": {"semitones"},
    "move_notes": {"offset_ticks"},
    "quantize_notes": {"grid_ticks"},
    "scale_durations": {"percent"},
    "change_velocity": {"velocity", "delta", "ramp"},
    "duplicate_notes": {"offset_ticks", "target_track"},
}


class EditError(ValueError):
    pass


def apply_edits(plan: dict, score: dict, operations: list[dict]) -> tuple[dict, dict]:
    if len(operations) > MAX_OPERATIONS:
        raise EditError("编辑操作数量超过限制。")
    plan = deepcopy(plan)
    score = deepcopy(score)
    for operation in operations:
        if not isinstance(operation, dict) or not isinstance(operation.get("type"), str):
            raise EditError("编辑操作格式无效。")
        kind = operation["type"]
        if kind == "update_plan":
            timing = (plan["meter"], plan["bars"])
            _update_plan(plan, operation.get("changes"), score.get("tracks"))
            if score and timing != (plan["meter"], plan["bars"]):
                score["length_ticks"] = score_length(plan, score["ppq"])
            if score and "tracks" in operation["changes"]:
                _sync_tracks(plan, score)
        elif kind == "set_instrument":
            track = _track(score, operation.get("track"))
            instrument = operation.get("instrument")
            if instrument not in (*TRACK_ROLES, "vocal"):
                raise EditError("乐器无效。")
            track["instrument"] = instrument
            if instrument == "vocal":
                validate_vocal(track)
        elif kind == "update_note":
            _update_note(score, operation)
        elif kind == "insert_notes":
            _insert_notes(score, operation)
        elif kind in BATCH_NOTE_FIELDS:
            _edit_selected_notes(plan, score, operation)
        else:
            raise EditError(f"不支持的编辑操作：{kind}")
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
        if instrument == "vocal":
            validate_vocal(track)
        if type(track.get("muted", False)) is not bool:
            raise EditError("轨道静音状态无效。")


def score_length(plan: dict, ppq: int) -> int:
    numerator, denominator = plan["meter"]
    return plan["bars"] * numerator * ppq * 4 // denominator


def _track(score: dict, role: object) -> dict:
    if not isinstance(role, str):
        raise EditError("音轨无效。")
    for track in score.get("tracks", []):
        if track.get("role") == role:
            return track
    raise EditError(f"找不到音轨：{role}")


def _note(track: dict, note_id: object) -> dict:
    for note in track.get("notes", []):
        if note.get("id") == note_id:
            return note
    raise EditError(f"找不到音符：{note_id}")


def _update_note(score: dict, operation: dict) -> None:
    track = _track(score, operation.get("track")); note = _note(track, operation.get("note_id"))
    changes = operation.get("changes")
    if not isinstance(changes, dict) or set(changes) - {"pitch", "tick", "duration", "velocity"}:
        raise EditError("音符 changes 无效。")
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


def _insert_notes(score: dict, operation: dict) -> None:
    track = _track(score, operation.get("track")); notes = operation.get("notes")
    if not isinstance(notes, list) or not notes or len(track["notes"]) + len(notes) > MAX_NOTES_PER_TRACK:
        raise EditError("插入音符数量无效。")
    snap = operation.get("snap", True)
    if type(snap) is not bool:
        raise EditError("snap 必须是布尔值。")
    existing = {note.get("id") for note in track["notes"]}
    for note in notes:
        if not isinstance(note, dict) or not isinstance(note.get("id"), str) or note["id"] in existing:
            raise EditError("插入音符 ID 无效或重复。")
        _validate_note(note)
        existing.add(note["id"])
        # Snap generated starts while keeping articulation and leaving existing notes alone.
        latest_start = score["length_ticks"] - note["duration"]
        if note["tick"] > latest_start:
            raise EditError("插入的音符超出工程长度。")
        tick = note["tick"]
        if snap:
            step = max(1, score["ppq"] // 2)
            tick = min((tick + step // 2) // step, latest_start // step) * step
        track["notes"].append({**note, "tick": tick})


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
