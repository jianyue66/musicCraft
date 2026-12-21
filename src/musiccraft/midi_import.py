"""Convert a Standard MIDI File into the workbench's editable score."""

from collections import defaultdict, deque
from heapq import merge
from io import BytesIO

from mido import MidiFile
from mido.midifiles.meta import KeySignatureError

from .editing import MAX_NOTES_PER_TRACK
from .instruments import match_gm_program
from .midi import DRUM_CHANNEL, INSTRUMENTS, PITCHED_CHANNELS, PPQ, MusicScore, Note, Track
from .planner import METERS, MusicPlan

METADATA_LABELS = {"set_tempo": "速度", "time_signature": "拍号", "key_signature": "调号"}


def _timed_events(track_index, track):
    tick = 0
    for message in track:
        tick += message.time
        yield tick, track_index, message


def _track_name(name: str) -> str:
    # Mido reads text as Latin-1. Prefer UTF-8 where the original bytes allow it.
    try:
        name = name.encode("latin1").decode("utf-8")
    except UnicodeDecodeError:
        pass
    cleaned = "".join(" " if ord(char) < 32 or char == "\x7f" else char for char in name)
    return " ".join(cleaned.split())[:100]


def decode_midi(data: bytes) -> tuple[MusicPlan, MusicScore]:
    try:
        midi = MidiFile(file=BytesIO(data))
    except (EOFError, OSError, ValueError, IndexError, KeySignatureError) as error:
        raise ValueError("文件损坏或不是标准 MIDI 文件。") from error
    if midi.type not in (0, 1) or midi.ticks_per_beat <= 0:
        raise ValueError("仅支持以四分音符 tick 计时的 Type 0 / Type 1 MIDI。")
    if not midi.tracks or (midi.type == 0 and len(midi.tracks) != 1):
        raise ValueError("MIDI 文件的音轨结构无效。")

    warnings = []
    metadata = {}
    channel_programs = [0] * 16
    track_programs: dict[tuple[int, int], int] = {}
    active = defaultdict(deque)
    parts = defaultdict(list)
    drum_sources = set()
    ignored_events = unmatched_notes = False
    end_tick = 0
    events = merge(*(_timed_events(i, track) for i, track in enumerate(midi.tracks)), key=lambda event: event[0])
    for tick, track_index, message in events:
        end_tick = tick
        kind = message.type
        if kind in METADATA_LABELS:
            first = metadata.setdefault(kind, message)
            if first.bytes() != message.bytes():
                warning = f"{METADATA_LABELS[kind]}变化只采用首次设置。"
                if warning not in warnings:
                    warnings.append(warning)
        elif kind == "program_change":
            track_programs[(track_index, message.channel)] = message.program
            channel_programs[message.channel] = message.program
        elif kind in {"note_on", "note_off"}:
            channel, pitch = message.channel, message.note
            key = (track_index, channel, pitch)
            if kind == "note_on" and message.velocity:
                program = track_programs.get((track_index, channel), channel_programs[channel])
                active[key].append((tick, message.velocity, program))
                continue
            starts = active.get(key)
            if not starts:
                unmatched_notes = True
                continue
            start, velocity, program = starts.popleft()
            if channel == DRUM_CHANNEL:
                drum_sources.add(track_index)
            part = parts[(track_index, channel) if channel != DRUM_CHANNEL else (None, DRUM_CHANNEL)]
            part.append((start, tick, pitch, velocity, program))
            if len(part) > MAX_NOTES_PER_TRACK:
                raise ValueError(f"每轨最多支持 {MAX_NOTES_PER_TRACK} 个音符。")
        elif not message.is_meta:
            ignored_events = True

    if not parts:
        raise ValueError("MIDI 文件中没有可导入的完整音符。")
    pitched_count = sum(channel != DRUM_CHANNEL for _, channel in parts)
    if pitched_count > len(PITCHED_CHANNELS):
        raise ValueError("工作台最多支持 15 条旋律轨道和一条鼓轨。")
    if unmatched_notes or any(active.values()):
        warnings.append("已忽略缺少起点或终点的音符事件。")
    if ignored_events:
        warnings.append("未保留踏板、弯音、控制器或系统专用事件。")

    tempo_event = metadata.get("set_tempo")
    if tempo_event and not tempo_event.tempo:
        raise ValueError("MIDI 文件的速度设置无效。")
    bpm = round(60_000_000 / tempo_event.tempo) if tempo_event else 120
    tempo = min(220, max(40, bpm))
    if tempo != bpm:
        warnings.append(f"速度 {bpm} BPM 超出工作台范围，调整为 {tempo} BPM。")
    meter_event = metadata.get("time_signature")
    meter = (meter_event.numerator, meter_event.denominator) if meter_event else (4, 4)
    if meter not in METERS:
        warnings.append(f"拍号 {meter[0]}/{meter[1]} 不受支持，改用 4/4；音符的四分音符时值不变。")
        meter = (4, 4)
    key_event = metadata.get("key_signature")
    signature = key_event.key if key_event else "C"
    mode = "minor" if signature.endswith("m") else "major"

    track_data = []
    approximate_instruments = program_changes = False
    for track_index, channel in sorted(parts, key=lambda part: (part[0] is None, part[0], part[1])):
        notes = sorted(parts[track_index, channel], key=lambda note: note[0])
        if channel == DRUM_CHANNEL:
            name = _track_name(midi.tracks[next(iter(drum_sources))].name) if len(drum_sources) == 1 else ""
            track_data.append(("drums", name or INSTRUMENTS["drums"][0], notes))
            continue
        program = notes[0][4]
        instrument, approximate = match_gm_program(program)
        approximate_instruments |= approximate
        program_changes |= any(note[4] != program for note in notes)
        name = _track_name(midi.tracks[track_index].name) or f"轨道 {track_index + 1} · 通道 {channel + 1}"
        track_data.append((instrument, name, notes))
    if approximate_instruments:
        warnings.append("部分 MIDI 音色已映射为工作台中程序编号最接近的音色。")
    if program_changes:
        warnings.append("轨道内的音色变化只采用第一个音符的音色。")

    def scale_tick(tick):
        return (tick * PPQ + midi.ticks_per_beat // 2) // midi.ticks_per_beat

    used_roles = set()
    tracks = []
    length = scale_tick(end_tick)
    for track_number, (instrument, name, notes) in enumerate(track_data, 1):
        role = instrument if instrument not in used_roles else f"track-{track_number}"
        used_roles.add(role)
        track = Track(role, name, [], instrument if role != instrument else None)
        for index, (start, end, pitch, velocity, _) in enumerate(notes, 1):
            tick = scale_tick(start)
            end = max(tick + 1, scale_tick(end))
            track.notes.append(Note(f"{role}-{index}", pitch, tick, end - tick, velocity))
            length = max(length, end)
        tracks.append(track)

    bar_ticks = meter[0] * PPQ * 4 // meter[1]
    bars = (length + bar_ticks - 1) // bar_ticks
    if bars > 32:
        raise ValueError("导入后的乐谱超过工作台支持的 32 小节。")
    plan = MusicPlan(tempo, signature.removesuffix("m"), mode, meter, bars, "pop",
                     tuple(track.role for track in tracks), tuple(warnings))
    return plan, MusicScore(PPQ, bars * bar_ticks, tracks)
