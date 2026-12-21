"""MusicPlan contract shared by the remote planner and MIDI arranger."""

from dataclasses import dataclass

from .instruments import PLAYABLE_ROLE_IDS

STYLES = ("pop", "lofi", "jazz", "rock", "ambient", "cinematic")
TRACK_ROLES = PLAYABLE_ROLE_IDS
MAX_NOTES_PER_TRACK = 4096
MAJOR_KEYS = "C Db D Eb E F F# G Ab A Bb B".split()
MINOR_KEYS = "C C# D Eb E F F# G G# A Bb B".split()
KEY_SIGNATURES = {
    "major": (*MAJOR_KEYS, "C#", "Cb", "Gb"),
    "minor": (*MINOR_KEYS, "D#", "A#", "Ab"),
}
METERS = ((3, 4), (4, 4), (6, 8))
PITCHES = dict(zip("CDEFGAB", (0, 2, 4, 5, 7, 9, 11)))


@dataclass(frozen=True)
class MusicPlan:
    tempo: int
    key: str
    mode: str
    meter: tuple[int, int]
    bars: int
    style: str
    tracks: tuple[str, ...]
    warnings: tuple[str, ...]
