"""Validate and apply the small edit language returned by the music model."""

from copy import deepcopy
from dataclasses import asdict

from .midi import arrange
from .planner import KEY_SIGNATURES, METERS, STYLES, TRACK_ROLES, MusicPlan

MAX_OPERATIONS = 100
MAX_NOTES_PER_TRACK = 4096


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
            _update_plan(plan, operation.get("changes"))
            if score and timing != (plan["meter"], plan["bars"]):
                score["length_ticks"] = score_length(plan, score["ppq"])
            if score and "tracks" in operation["changes"]:
                _sync_tracks(plan, score)
        elif kind == "set_instrument":
            track = _track(score, operation.get("track"))
            instrument = operation.get("instrument")
            if instrument not in TRACK_ROLES or (instrument == "drums") != (track["role"] == "drums"):
                raise EditError("乐器无效，鼓组和旋律音轨不能互换音色。")
            track["instrument"] = instrument
        elif kind == "update_note":
            _update_note(score, operation)
        elif kind == "delete_notes":
            _delete_notes(score, operation)
        elif kind == "insert_notes":
            _insert_notes(score, operation)
        elif kind == "transpose_notes":
            _transpose_notes(score, operation)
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


def _update_plan(plan: dict, changes: object) -> None:
    if not isinstance(changes, dict) or not changes:
        raise EditError("update_plan 缺少 changes。")
    allowed = {"tempo", "key", "mode", "meter", "bars", "style", "tracks"}
    if set(changes) - allowed:
        raise EditError("MusicPlan 包含不支持的字段。")
    candidate = {**plan, **changes}
    validate_plan(candidate)
    plan.update(changes)


def validate_plan(candidate: dict) -> None:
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
    tracks = candidate.get("tracks")
    if not isinstance(tracks, list) or not tracks or any(track not in TRACK_ROLES for track in tracks) or len(set(tracks)) != len(tracks):
        raise EditError("音轨列表无效。")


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
    _validate_note(note)


def _delete_notes(score: dict, operation: dict) -> None:
    track = _track(score, operation.get("track")); ids = operation.get("note_ids")
    if not isinstance(ids, list) or not ids:
        raise EditError("note_ids 无效。")
    if any(not any(note.get("id") == note_id for note in track["notes"]) for note_id in ids):
        raise EditError("删除目标中包含不存在的音符。")
    track["notes"] = [note for note in track["notes"] if note.get("id") not in ids]


def _insert_notes(score: dict, operation: dict) -> None:
    track = _track(score, operation.get("track")); notes = operation.get("notes")
    if not isinstance(notes, list) or not notes or len(track["notes"]) + len(notes) > MAX_NOTES_PER_TRACK:
        raise EditError("插入音符数量无效。")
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
        step = score["ppq"] // 2
        tick = min((note["tick"] + step // 2) // step, latest_start // step) * step
        track["notes"].append({**note, "tick": tick})


def _transpose_notes(score: dict, operation: dict) -> None:
    track = _track(score, operation.get("track")); ids = operation.get("note_ids")
    semitones = operation.get("semitones")
    if not isinstance(ids, list) or not ids or type(semitones) is not int or not -24 <= semitones <= 24:
        raise EditError("移调操作无效。")
    for note_id in ids:
        note = _note(track, note_id); note["pitch"] += semitones; _validate_note(note)


def _validate_note(note: dict) -> None:
    if not isinstance(note.get("id"), str) or type(note.get("pitch")) is not int or not 0 <= note["pitch"] <= 127 or type(note.get("tick")) is not int or note["tick"] < 0 or type(note.get("duration")) is not int or not 1 <= note["duration"] <= 3840 or type(note.get("velocity")) is not int or not 1 <= note["velocity"] <= 127:
        raise EditError("音符必须包含有效的 id、pitch、tick、duration 和 velocity。")
