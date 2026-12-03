"""Arrange a MusicPlan and export the same notes used by the browser preview."""

from dataclasses import dataclass
from io import BytesIO

from mido import Message, MetaMessage, MidiFile, MidiTrack, bpm2tempo

from .planner import MusicPlan, PITCHES

PPQ = 480
SCALES = {"major": (0, 2, 4, 5, 7, 9, 11), "minor": (0, 2, 3, 5, 7, 8, 10)}
PROGRESSIONS = {
    "pop": (0, 4, 5, 3), "lofi": (0, 5, 2, 4), "jazz": (1, 4, 0, 5),
    "rock": (0, 3, 4, 3), "ambient": (0, 5, 3, 0), "cinematic": (0, 5, 3, 4),
}
INSTRUMENTS = {
    "piano": ("钢琴", "Piano", 0, 0), "bass": ("贝斯", "Bass", 33, 1),
    "melody": ("旋律 · 弦乐", "Strings", 48, 2), "drums": ("鼓组", "Drums", None, 9),
    "electric_piano": ("电钢琴", "Electric Piano", 4, 3),
    "nylon_guitar": ("尼龙弦吉他", "Nylon Guitar", 24, 4),
    "violin": ("小提琴", "Violin", 40, 5),
    "cello": ("大提琴", "Cello", 42, 6),
    "flute": ("长笛", "Flute", 73, 7),
    "pad": ("合成器 Pad", "Warm Pad", 89, 8),
}


@dataclass(frozen=True)
class Note:
    id: str
    pitch: int
    tick: int
    duration: int
    velocity: int


@dataclass
class Track:
    role: str
    name: str
    notes: list[Note]
    instrument: str | None = None


@dataclass
class MusicScore:
    ppq: int
    length_ticks: int
    tracks: list[Track]


def arrange(plan: MusicPlan, seed_melody: list[dict] | None = None) -> MusicScore:
    numerator, denominator = plan.meter
    bar_ticks = numerator * PPQ * 4 // denominator
    pulse_count = 2 if plan.meter == (6, 8) else numerator
    pulse = bar_ticks // pulse_count
    root = PITCHES[plan.key[0]] + {"#": 1, "b": -1, "": 0}[plan.key[1:]]
    scale = SCALES[plan.mode]
    progression = PROGRESSIONS[plan.style]
    tracks = {role: Track(role, INSTRUMENTS[role][0], []) for role in plan.tracks}
    eighth_ticks = PPQ // 2

    def add(role: str, pitch: int, tick: int, duration: int, velocity: int) -> None:
        if role in tracks:
            # Generated note starts always land on the same eighth-note grid shown by the editor.
            last_start = plan.bars * bar_ticks - duration
            aligned_tick = min(round(tick / eighth_ticks), last_start // eighth_ticks) * eighth_ticks
            tracks[role].notes.append(Note(f"{role}-{len(tracks[role].notes) + 1}", pitch, aligned_tick, duration, velocity))

    for bar in range(plan.bars):
        start = bar * bar_ticks
        degree = 0 if bar == plan.bars - 1 else progression[bar % len(progression)]
        offsets = (0, 2, 4, 6) if plan.style in {"lofi", "jazz"} else (0, 2, 4)
        chord = [root + scale[(degree + i) % 7] + 12 * ((degree + i) // 7) for i in offsets]
        if plan.style in {"ambient", "cinematic"}:
            for pitch in chord:
                add("piano", 48 + pitch, start, bar_ticks - 20, 61)
                add("electric_piano", 48 + pitch, start, bar_ticks - 20, 59)
        else:
            for beat in range(pulse_count):
                for pitch in chord:
                    add("piano", 48 + pitch, start + beat * pulse, pulse - 40, 75 if beat == 0 else 65)
                    add("electric_piano", 48 + pitch, start + beat * pulse, pulse - 40, 68 if beat == 0 else 58)

        for pitch in chord[:3]:
            add("pad", 48 + pitch, start, bar_ticks - 15, 48)
        add("cello", 48 + chord[0], start, bar_ticks - 35, 60)
        for step, offset in enumerate(range(0, bar_ticks, eighth_ticks)):
            add("nylon_guitar", 48 + chord[(0, 1, 2, 1)[step % 4]], start + offset, eighth_ticks - 30, 65 if step % 2 == 0 else 54)

        for beat in range(pulse_count):
            tick = start + beat * pulse
            add("bass", 36 + chord[0 if beat % 2 == 0 else 2], tick, pulse - 35, 85 if beat == 0 else 73)
            if plan.style != "ambient" or beat == 0:
                add("drums", 36 if beat % 2 == 0 else 38, tick, 90, 100 if beat == 0 else 80)
            if plan.style != "ambient":
                for offset in range(0, pulse, eighth_ticks):
                    add("drums", 42, tick + offset, 55, 60 if offset == 0 else 44)

        lead_roles = [role for role in ("melody", "violin", "flute") if role in tracks]
        if seed_melody:
            for index, seed in enumerate(seed_melody):
                tick = start + seed["tick"] % bar_ticks
                pitch = 60 + root + scale[seed["degree"] % 7] + 12 * (seed["degree"] // 7)
                for voice, role in enumerate(lead_roles):
                    add(role, pitch + 12 * voice, tick, min(seed["duration"], bar_ticks - (tick - start)), 79 - voice * 8 if index == 0 else 67 - voice * 8)
        else:
            motif = (0, 1, 2, 1) if bar % 2 == 0 else (2, 1, 0, -1)
            for beat in range(pulse_count):
                offset = 0 if beat == 0 else motif[beat]
                pitch = 60 + chord[0] if beat == 0 else 60 + root + scale[(degree + offset) % 7]
                for voice, role in enumerate(lead_roles):
                    add(role, pitch + 12 * voice, start + beat * pulse, pulse - 55, 79 - voice * 8 if beat == 0 else 67 - voice * 8)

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
    for part in score.tracks:
        instrument = part.role if part.instrument is None else part.instrument
        if (instrument == "drums") != (part.role == "drums"):
            raise ValueError("鼓组和旋律音轨不能互换音色。")
        _, name, program, _ = INSTRUMENTS[instrument]
        channel = INSTRUMENTS[part.role][3]
        track = midi.add_track(name)
        if program is not None:
            track.append(Message("program_change", channel=channel, program=program))
        events = []
        for note in part.notes:
            events.append((note.tick, note.velocity, note.pitch))
            events.append((note.tick + note.duration, 0, note.pitch))
        previous = 0
        for tick, velocity, pitch in sorted(events):
            track.append(Message("note_on" if velocity else "note_off", channel=channel,
                                 note=pitch, velocity=velocity, time=tick - previous))
            previous = tick
        track.append(MetaMessage("end_of_track", time=score.length_ticks - previous))

    output = BytesIO()
    midi.save(file=output)
    return output.getvalue()
