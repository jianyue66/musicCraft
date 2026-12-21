"""Arrange a MusicPlan and export the same notes used by the browser preview."""

from dataclasses import dataclass
from io import BytesIO

from mido import Message, MetaMessage, MidiFile, MidiTrack, bpm2tempo
from mido.midifiles.meta import UnknownMetaMessage

from .instruments import INSTRUMENT_MAP, LEGACY_INSTRUMENTS_TUPLE_MAP
from .planner import MusicPlan, PITCHES
from .voice import normalize_ai_vocal_notes

PPQ = 480
DRUM_CHANNEL = 9
PITCHED_CHANNELS = tuple(channel for channel in range(16) if channel != DRUM_CHANNEL)
SCALES = {"major": (0, 2, 4, 5, 7, 9, 11), "minor": (0, 2, 3, 5, 7, 8, 10)}
PROGRESSIONS = {
    "pop": (0, 4, 5, 3), "lofi": (0, 5, 2, 4), "jazz": (1, 4, 0, 5),
    "rock": (0, 3, 4, 3), "ambient": (0, 5, 3, 0), "cinematic": (0, 5, 3, 4),
}
INSTRUMENTS = LEGACY_INSTRUMENTS_TUPLE_MAP


@dataclass(frozen=True)
class Note:
    id: str
    pitch: int
    tick: int
    duration: int
    velocity: int
    vocal: dict | None = None


@dataclass
class Track:
    role: str
    name: str
    notes: list[Note]
    instrument: str | None = None
    muted: bool = False
    voice_bank: str | None = None
    root_pitch: int = 60
    volume: int = 100
    pan: int = 0


@dataclass
class MusicScore:
    ppq: int
    length_ticks: int
    tracks: list[Track]


def _fit_pitch_range(pitch: int, low: int, high: int) -> int:
    while pitch < low and pitch + 12 <= 127:
        pitch += 12
    while pitch > high and pitch - 12 >= 0:
        pitch -= 12
    return max(0, min(127, pitch))


def arrange(
    plan: MusicPlan,
    seed_melody: list[dict] | None = None,
    *,
    bar_degrees: list[int] | tuple[int, ...] | None = None,
) -> MusicScore:
    numerator, denominator = plan.meter
    bar_ticks = numerator * PPQ * 4 // denominator
    pulse_count = 2 if plan.meter == (6, 8) else numerator
    pulse = bar_ticks // pulse_count
    root = PITCHES[plan.key[0]] + {"#": 1, "b": -1, "": 0}[plan.key[1:]]
    scale = SCALES[plan.mode]
    progression = PROGRESSIONS[plan.style]
    tracks = {
        role: Track(role, "人声" if role == "vocal" else INSTRUMENTS[role][0], [], instrument="vocal" if role == "vocal" else None)
        for role in plan.tracks
    }
    eighth_ticks = PPQ // 2

    by_arrange_role: dict[str, list[str]] = {}
    for role in plan.tracks:
        spec = INSTRUMENT_MAP[role]
        by_arrange_role.setdefault(spec.arrange_role, []).append(role)

    chord_roles = by_arrange_role.get("chord_comp", [])
    pad_roles = by_arrange_role.get("pad", [])
    low_bowed_roles = by_arrange_role.get("low_bowed", [])
    arpeggio_roles = by_arrange_role.get("arpeggio", [])
    bass_roles = by_arrange_role.get("bass", [])
    drum_roles = by_arrange_role.get("drums", [])
    lead_roles = [role for role in plan.tracks if INSTRUMENT_MAP[role].arrange_role in ("lead", "lead_high")]

    def add(role: str, pitch: int, tick: int, duration: int, velocity: int) -> None:
        if role in tracks:
            # Generated note starts always land on the same eighth-note grid shown by the editor.
            last_start = plan.bars * bar_ticks - duration
            aligned_tick = min(round(tick / eighth_ticks), last_start // eighth_ticks) * eighth_ticks
            tracks[role].notes.append(Note(f"{role}-{len(tracks[role].notes) + 1}", pitch, aligned_tick, duration, velocity))

    for bar in range(plan.bars):
        start = bar * bar_ticks
        if bar_degrees is not None and bar < len(bar_degrees):
            degree = int(bar_degrees[bar]) % 7
        else:
            degree = 0 if bar == plan.bars - 1 else progression[bar % len(progression)]
        offsets = (0, 2, 4, 6) if plan.style in {"lofi", "jazz"} else (0, 2, 4)
        chord = [root + scale[(degree + i) % 7] + 12 * ((degree + i) // 7) for i in offsets]

        for role in chord_roles:
            low, high = INSTRUMENT_MAP[role].pitch_range
            if plan.style in {"ambient", "cinematic"}:
                vel = 61 if role == "piano" else 59
                for pitch in chord:
                    add(role, _fit_pitch_range(48 + pitch, low, high), start, bar_ticks - 20, vel)
            else:
                for beat in range(pulse_count):
                    vel = (75 if beat == 0 else 65) if role == "piano" else (68 if beat == 0 else 58)
                    for pitch in chord:
                        add(role, _fit_pitch_range(48 + pitch, low, high), start + beat * pulse, pulse - 40, vel)

        for role in pad_roles:
            low, high = INSTRUMENT_MAP[role].pitch_range
            for pitch in chord[:3]:
                add(role, _fit_pitch_range(48 + pitch, low, high), start, bar_ticks - 15, 48)

        for role in low_bowed_roles:
            low, high = INSTRUMENT_MAP[role].pitch_range
            add(role, _fit_pitch_range(48 + chord[0], low, high), start, bar_ticks - 35, 60)

        for role in arpeggio_roles:
            low, high = INSTRUMENT_MAP[role].pitch_range
            for step, offset in enumerate(range(0, bar_ticks, eighth_ticks)):
                raw_pitch = 48 + chord[(0, 1, 2, 1)[step % 4]]
                add(role, _fit_pitch_range(raw_pitch, low, high), start + offset, eighth_ticks - 30, 65 if step % 2 == 0 else 54)

        for beat in range(pulse_count):
            tick = start + beat * pulse
            for role in bass_roles:
                low, high = INSTRUMENT_MAP[role].pitch_range
                add(role, _fit_pitch_range(36 + chord[0 if beat % 2 == 0 else 2], low, high), tick, pulse - 35, 85 if beat == 0 else 73)
            for role in drum_roles:
                if plan.style != "ambient" or beat == 0:
                    add(role, 36 if beat % 2 == 0 else 38, tick, 90, 100 if beat == 0 else 80)
                if plan.style != "ambient":
                    for offset in range(0, pulse, eighth_ticks):
                        add(role, 42, tick + offset, 55, 60 if offset == 0 else 44)

        if seed_melody:
            for index, seed in enumerate(seed_melody):
                duration = min(seed["duration"], bar_ticks - seed["tick"])
                last_grid = (bar_ticks - duration) // eighth_ticks
                tick = start + min(round(seed["tick"] / eighth_ticks), last_grid) * eighth_ticks
                pitch = 60 + root + scale[seed["degree"] % 7] + 12 * (seed["degree"] // 7)
                for voice, role in enumerate(lead_roles):
                    raw_pitch = pitch + 12 * voice
                    if role not in ("melody", "violin", "flute"):
                        low, high = INSTRUMENT_MAP[role].pitch_range
                        raw_pitch = _fit_pitch_range(raw_pitch, low, high)
                    add(role, raw_pitch, tick, duration, 79 - voice * 8 if index == 0 else 67 - voice * 8)
        else:
            motif = (0, 1, 2, 1) if bar % 2 == 0 else (2, 1, 0, -1)
            for beat in range(pulse_count):
                offset = 0 if beat == 0 else motif[beat]
                pitch = 60 + chord[0] if beat == 0 else 60 + root + scale[(degree + offset) % 7]
                for voice, role in enumerate(lead_roles):
                    raw_pitch = pitch + 12 * voice
                    if role not in ("melody", "violin", "flute"):
                        low, high = INSTRUMENT_MAP[role].pitch_range
                        raw_pitch = _fit_pitch_range(raw_pitch, low, high)
                    add(role, raw_pitch, start + beat * pulse, pulse - 55, 79 - voice * 8 if beat == 0 else 67 - voice * 8)

    for role, track in tracks.items():
        if INSTRUMENT_MAP[role].is_vocal and track.notes:
            normalized = normalize_ai_vocal_notes(
                [
                    {"pitch": n.pitch, "tick": n.tick, "duration": n.duration, "velocity": n.velocity}
                    for n in track.notes
                ],
                bar_ticks=bar_ticks,
                length_ticks=plan.bars * bar_ticks,
                ppq=PPQ,
            )
            track.notes = [
                Note(f"{role}-{idx}", item["pitch"], item["tick"], item["duration"], item["velocity"])
                for idx, item in enumerate(normalized, 1)
            ]

    return MusicScore(PPQ, plan.bars * bar_ticks, list(tracks.values()))


def encode_midi(plan: MusicPlan, score: MusicScore) -> bytes:
    midi = MidiFile(type=1, ticks_per_beat=score.ppq)
    numerator, denominator = plan.meter
    midi.add_track("Conductor").extend([
        MetaMessage("set_tempo", tempo=bpm2tempo(plan.tempo)),
        MetaMessage("time_signature", numerator=numerator, denominator=denominator,
                    clocks_per_click=36 if plan.meter == (6, 8) else 24),
        MetaMessage("key_signature", key=plan.key + ("m" if plan.mode == "minor" else "")),
        MetaMessage("end_of_track", time=score.length_ticks),
    ])
    instruments = [INSTRUMENTS["piano" if part.instrument == "vocal" else part.instrument or part.role]
                   for part in score.tracks]
    if sum(instrument[2] is None for instrument in instruments) > 1:
        raise ValueError("标准 MIDI 导出只支持一条鼓组轨道。")
    if sum(instrument[2] is not None for instrument in instruments) > len(PITCHED_CHANNELS):
        raise ValueError("标准 MIDI 导出最多支持 15 条旋律轨道。")
    # Keep the original channels for legacy roles when possible. Assign each
    # additional pitched track a separate free channel, even for repeated sounds.
    preferred: dict[str, int] = {}
    used_channels: set[int] = set()
    for part, instrument in zip(score.tracks, instruments):
        if instrument[2] is not None and part.role in INSTRUMENTS and part.role != "drums":
            preferred_channel = INSTRUMENTS[part.role][3]
            if preferred_channel is not None and preferred_channel not in used_channels:
                preferred[part.role] = preferred_channel
                used_channels.add(preferred_channel)
    free_channels = iter(channel for channel in PITCHED_CHANNELS if channel not in used_channels)
    for part, instrument in zip(score.tracks, instruments):
        _, fallback_name, program, _ = instrument
        if program is None:
            channel = DRUM_CHANNEL
        else:
            channel = preferred[part.role] if part.role in preferred else next(free_channels)
        track = midi.add_track()
        # Write UTF-8 track names without changing Mido's process-wide meta charset.
        track.append(UnknownMetaMessage(0x03, data=(part.name or fallback_name).encode("utf-8")))
        if program is not None:
            track.append(Message("program_change", channel=channel, program=program))
        if part.volume != 100:
            cc_vol = max(0, min(127, part.volume))
            track.append(Message("control_change", channel=channel, control=7, value=cc_vol, time=0))
        if part.pan != 0:
            cc_pan = max(0, min(127, round(64 + part.pan * 63 / 100)))
            track.append(Message("control_change", channel=channel, control=10, value=cc_pan, time=0))
        events = []
        for note in part.notes:
            events.append((note.tick, note.velocity, note.pitch))
            events.append((note.tick + note.duration, 0, note.pitch))
        previous = 0
        # End a note before retriggering it at the same tick, but keep the
        # original order of simultaneous onsets (notably for overlapping notes).
        for tick, velocity, pitch in sorted(events, key=lambda event: (event[0], event[1] != 0)):
            track.append(Message("note_on" if velocity else "note_off", channel=channel,
                                 note=pitch, velocity=velocity, time=tick - previous))
            previous = tick
        track.append(MetaMessage("end_of_track", time=score.length_ticks - previous))

    output = BytesIO()
    midi.save(file=output)
    return output.getvalue()
