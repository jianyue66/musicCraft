"""Unified catalog of instruments, categories, GM mappings, and Web Audio synth profiles."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

INSTRUMENT_PREFS_SETTING = "instrument_preferences"
LEGACY_ROLE_ORDER = (
    "piano",
    "bass",
    "drums",
    "melody",
    "electric_piano",
    "nylon_guitar",
    "violin",
    "cello",
    "flute",
    "pad",
)
DEFAULT_FAVORITE_INSTRUMENTS = (
    "piano",
    "electric_piano",
    "nylon_guitar",
    "bass",
    "melody",
    "violin",
    "flute",
    "pad",
    "drums",
    "vocal",
)
MIDIGPT_MERGED_PROGRAMS = frozenset({
    0, 1, 2, 4, 5, 16, 17, 18, 19, 20, 33, 34, 36, 37, 38, 39,
    48, 49, 50, 51, 62, 63, 88, 89, 90, 91, 92, 93, 94, 95,
})
MAX_RECENT_INSTRUMENTS = 12


@dataclass(frozen=True)
class InstrumentCategory:
    id: str
    zh_name: str
    en_name: str
    color: str
    order: int


@dataclass(frozen=True)
class InstrumentSpec:
    id: str
    zh_name: str
    en_name: str
    category: str
    gm_program: int | None
    preferred_channel: int | None
    arrange_role: str
    pitch_range: tuple[int, int]
    color: str
    aliases: tuple[str, ...]
    synth: dict[str, Any]
    is_drum: bool = False
    is_vocal: bool = False

    @property
    def midigpt_merged(self) -> bool:
        return self.gm_program is not None and self.gm_program in MIDIGPT_MERGED_PROGRAMS

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["pitch_range"] = list(self.pitch_range)
        data["aliases"] = list(self.aliases)
        data["midigpt_merged"] = self.midigpt_merged
        return data


INSTRUMENT_CATEGORIES: tuple[InstrumentCategory, ...] = (
    InstrumentCategory("keys", "键盘", "Keyboards", "#e8b86d", 1),
    InstrumentCategory("guitar", "吉他与拨弦", "Guitars & Plucked", "#cf986f", 2),
    InstrumentCategory("bass", "贝斯", "Bass", "#61c7cf", 3),
    InstrumentCategory("strings", "弦乐", "Strings", "#e79293", 4),
    InstrumentCategory("woodwind", "木管", "Woodwinds", "#82cfb7", 5),
    InstrumentCategory("brass", "铜管", "Brass", "#e3a066", 6),
    InstrumentCategory("synth", "合成器与合唱", "Synth & Choir", "#7da3ef", 7),
    InstrumentCategory("percussion", "旋律打击乐", "Chromatic Percussion", "#b8cf72", 8),
    InstrumentCategory("ethnic", "民族特色", "Ethnic & World", "#c885d9", 9),
    InstrumentCategory("rhythm_vocal", "鼓组与人声", "Drums & Vocal", "#78c58c", 10),
)

INSTRUMENT_CATALOG: tuple[InstrumentSpec, ...] = (
    # --- 1. Keyboards ---
    InstrumentSpec(
        "piano", "钢琴", "Piano", "keys", 0, 0, "chord_comp", (36, 84), "#b77bf0",
        ("大钢琴", "原声钢琴", "acoustic grand piano", "grand piano", "keys"),
        {"wave": "triangle", "harmonics": [1, 0.36, 0.14, 0.06], "attack": 0.008, "decay": 0.45, "sustain": 0.18, "release": 0.18, "cutoff": 3600, "cutoff_end": 1200},
    ),
    InstrumentSpec(
        "electric_piano", "电钢琴", "Electric Piano", "keys", 4, 3, "chord_comp", (40, 84), "#ef96cb",
        ("罗兹", "电钢", "rhodes", "ep"),
        {"wave": "sine", "harmonics": [1, 0.24, 0.16, 0.07], "attack": 0.006, "decay": 0.34, "sustain": 0.15, "release": 0.16, "cutoff": 3200, "vibrato": 4, "vibrato_rate": 4.5},
    ),
    InstrumentSpec(
        "harpsichord", "羽管键琴", "Harpsichord", "keys", 6, None, "arpeggio", (48, 84), "#e8b86d",
        ("大键琴", "巴洛克", "clavicembalo"),
        {"wave": "sawtooth", "attack": 0.003, "decay": 0.28, "sustain": 0.10, "release": 0.10, "cutoff": 4400, "cutoff_end": 1500, "q": 1.6},
    ),
    InstrumentSpec(
        "clavinet", "击弦古钢琴", "Clavinet", "keys", 7, None, "chord_comp", (43, 81), "#dfa75c",
        ("放克键盘", "clavi", "funk"),
        {"wave": "square", "attack": 0.003, "decay": 0.22, "sustain": 0.09, "release": 0.08, "cutoff": 3800, "cutoff_end": 900, "q": 3.0},
    ),
    InstrumentSpec(
        "organ", "电风琴", "Drawbar Organ", "keys", 16, None, "pad", (43, 84), "#f0bf7a",
        ("爵士风琴", "哈蒙德", "hammond", "drawbar organ"),
        {"wave": "sine", "harmonics": [1, 0.85, 0.6, 0.45, 0.22, 0.15], "attack": 0.012, "decay": 0.08, "sustain": 0.86, "release": 0.09, "cutoff": 3600, "vibrato": 5, "vibrato_rate": 5.5},
    ),
    InstrumentSpec(
        "church_organ", "管风琴", "Church Organ", "keys", 19, None, "pad", (36, 84), "#d49c57",
        ("教堂管风琴", "pipe organ"),
        {"wave": "sawtooth", "harmonics": [1, 0.72, 0.52, 0.4, 0.28, 0.18], "attack": 0.04, "decay": 0.12, "sustain": 0.90, "release": 0.22, "cutoff": 2800, "detune": 6},
    ),
    InstrumentSpec(
        "accordion", "手风琴", "Accordion", "keys", 21, None, "chord_comp", (48, 81), "#e7aa6b",
        ("巴扬", "法国香颂", "bayan"),
        {"wave": "sawtooth", "attack": 0.03, "decay": 0.15, "sustain": 0.78, "release": 0.10, "cutoff": 2600, "detune": 9, "vibrato": 6, "vibrato_rate": 5.2},
    ),

    # --- 2. Guitars & Plucked ---
    InstrumentSpec(
        "nylon_guitar", "尼龙弦吉他", "Nylon Guitar", "guitar", 24, 4, "arpeggio", (40, 76), "#cf986f",
        ("古典吉他", "木吉他", "classical guitar", "acoustic guitar"),
        {"wave": "triangle", "harmonics": [1, 0.64, 0.33, 0.18, 0.08], "attack": 0.003, "decay": 0.24, "sustain": 0.10, "release": 0.12, "cutoff": 2800, "cutoff_end": 1100},
    ),
    InstrumentSpec(
        "steel_guitar", "民谣钢弦吉他", "Steel Guitar", "guitar", 25, None, "arpeggio", (40, 76), "#db9e68",
        ("民谣吉他", "钢弦吉他", "folk guitar"),
        {"wave": "triangle", "harmonics": [1, 0.72, 0.45, 0.28, 0.16, 0.09], "attack": 0.002, "decay": 0.26, "sustain": 0.12, "release": 0.12, "cutoff": 4200, "cutoff_end": 1400},
    ),
    InstrumentSpec(
        "jazz_guitar", "爵士吉他", "Jazz Guitar", "guitar", 26, None, "chord_comp", (40, 76), "#c08c63",
        ("空心电吉他", "hollow body"),
        {"wave": "sine", "harmonics": [1, 0.45, 0.15, 0.05], "attack": 0.005, "decay": 0.28, "sustain": 0.14, "release": 0.12, "cutoff": 1900, "cutoff_end": 850},
    ),
    InstrumentSpec(
        "clean_guitar", "清音电吉他", "Clean Electric Guitar", "guitar", 27, None, "arpeggio", (40, 79), "#e0a87e",
        ("电吉他", "清音", "clean electric"),
        {"wave": "triangle", "harmonics": [1, 0.58, 0.32, 0.2, 0.1], "attack": 0.004, "decay": 0.25, "sustain": 0.18, "release": 0.14, "cutoff": 3400, "cutoff_end": 1500, "detune": 4},
    ),
    InstrumentSpec(
        "muted_guitar", "闷音电吉他", "Muted Guitar", "guitar", 28, None, "arpeggio", (40, 76), "#b5825a",
        ("制音吉他", "palm mute", "funk guitar"),
        {"wave": "triangle", "harmonics": [1, 0.5, 0.2, 0.08], "attack": 0.002, "decay": 0.09, "sustain": 0.04, "release": 0.05, "cutoff": 2200, "cutoff_end": 700, "q": 2.0},
    ),
    InstrumentSpec(
        "overdrive_guitar", "过载电吉他", "Overdriven Guitar", "guitar", 29, None, "lead", (40, 81), "#e08458",
        ("过载吉他", "摇滚主音", "overdrive"),
        {"wave": "sawtooth", "attack": 0.005, "decay": 0.22, "sustain": 0.55, "release": 0.15, "cutoff": 2600, "cutoff_end": 1700, "drive": 0.45, "vibrato": 5, "vibrato_rate": 5.5},
    ),
    InstrumentSpec(
        "distortion_guitar", "失真电吉他", "Distortion Guitar", "guitar", 30, None, "chord_comp", (40, 81), "#d96852",
        ("失真吉他", "重金属", "金属节奏", "distortion"),
        {"wave": "sawtooth", "attack": 0.004, "decay": 0.20, "sustain": 0.65, "release": 0.14, "cutoff": 2200, "cutoff_end": 1500, "drive": 0.85, "detune": 6},
    ),
    InstrumentSpec(
        "harp", "竖琴", "Orchestral Harp", "guitar", 46, None, "arpeggio", (36, 88), "#e6ba95",
        ("交响竖琴", "拨弦"),
        {"wave": "sine", "harmonics": [1, 0.32, 0.12, 0.05], "attack": 0.004, "decay": 0.42, "sustain": 0.08, "release": 0.22, "cutoff": 3000, "cutoff_end": 900},
    ),

    # --- 3. Bass ---
    InstrumentSpec(
        "bass", "贝斯", "Bass", "bass", 33, 1, "bass", (28, 55), "#61c7cf",
        ("电贝斯", "指弹贝斯", "finger bass", "electric bass"),
        {"wave": "sine", "harmonics": [1, 0.42, 0.16, 0.05], "attack": 0.008, "decay": 0.32, "sustain": 0.30, "release": 0.10, "cutoff": 1100, "cutoff_end": 480},
    ),
    InstrumentSpec(
        "acoustic_bass", "原声木贝斯", "Acoustic Bass", "bass", 32, None, "bass", (28, 55), "#54aeb5",
        ("原声贝斯", "爵士贝斯", "upright bass", "double bass"),
        {"wave": "triangle", "harmonics": [1, 0.3, 0.1], "attack": 0.015, "decay": 0.28, "sustain": 0.22, "release": 0.12, "cutoff": 760, "cutoff_end": 360},
    ),
    InstrumentSpec(
        "fretless_bass", "无品贝斯", "Fretless Bass", "bass", 35, None, "bass", (28, 57), "#6bd4dc",
        ("无品电贝斯", "滑音贝斯"),
        {"wave": "sine", "harmonics": [1, 0.48, 0.2, 0.08], "attack": 0.02, "decay": 0.28, "sustain": 0.48, "release": 0.14, "cutoff": 1250, "vibrato": 5, "vibrato_rate": 4.2},
    ),
    InstrumentSpec(
        "slap_bass", "击弦贝斯", "Slap Bass", "bass", 36, None, "bass", (28, 55), "#74dce4",
        ("放克贝斯", "slap"),
        {"wave": "sawtooth", "harmonics": [1, 0.65, 0.42, 0.26, 0.12], "attack": 0.003, "decay": 0.18, "sustain": 0.20, "release": 0.08, "cutoff": 2600, "cutoff_end": 620, "q": 2.4},
    ),
    InstrumentSpec(
        "synth_bass", "合成贝斯", "Synth Bass", "bass", 38, None, "bass", (28, 55), "#4c9ec7",
        ("电子贝斯", "sub bass"),
        {"wave": "sawtooth", "attack": 0.004, "decay": 0.22, "sustain": 0.42, "release": 0.08, "cutoff": 1650, "cutoff_end": 420, "q": 3.8},
    ),

    # --- 4. Strings ---
    InstrumentSpec(
        "melody", "旋律 · 弦乐", "Strings", "strings", 48, 2, "lead", (48, 84), "#eab565",
        ("弦乐合奏", "弦乐群", "strings ensemble"),
        {"wave": "sawtooth", "attack": 0.06, "decay": 0.18, "sustain": 0.78, "release": 0.20, "cutoff": 2400, "detune": 10, "vibrato": 6, "vibrato_rate": 5.0},
    ),
    InstrumentSpec(
        "violin", "小提琴", "Violin", "strings", 40, 5, "lead", (55, 93), "#e79293",
        ("独奏小提琴", "solo violin"),
        {"wave": "sawtooth", "attack": 0.06, "decay": 0.14, "sustain": 0.80, "release": 0.14, "cutoff": 3200, "vibrato": 12, "vibrato_rate": 5.5},
    ),
    InstrumentSpec(
        "viola", "中提琴", "Viola", "strings", 41, None, "low_bowed", (48, 81), "#d9828b",
        ("中提", "bowed"),
        {"wave": "sawtooth", "attack": 0.07, "decay": 0.15, "sustain": 0.78, "release": 0.16, "cutoff": 2100, "vibrato": 9, "vibrato_rate": 5.0},
    ),
    InstrumentSpec(
        "cello", "大提琴", "Cello", "strings", 42, 6, "low_bowed", (36, 72), "#aa93e0",
        ("大提", "violoncello"),
        {"wave": "sawtooth", "attack": 0.08, "decay": 0.16, "sustain": 0.82, "release": 0.18, "cutoff": 1150, "vibrato": 7, "vibrato_rate": 4.5},
    ),
    InstrumentSpec(
        "contrabass", "低音提琴", "Contrabass", "strings", 43, None, "bass", (28, 55), "#917cc9",
        ("倍大提琴", "低提"),
        {"wave": "sawtooth", "attack": 0.09, "decay": 0.18, "sustain": 0.75, "release": 0.18, "cutoff": 720, "vibrato": 4, "vibrato_rate": 4.0},
    ),
    InstrumentSpec(
        "tremolo_strings", "震音弦乐", "Tremolo Strings", "strings", 44, None, "pad", (48, 84), "#ed9ea7",
        ("碎弓弦乐", "紧张弦乐", "tremolo"),
        {"wave": "sawtooth", "attack": 0.05, "decay": 0.10, "sustain": 0.82, "release": 0.18, "cutoff": 2700, "detune": 12, "vibrato": 16, "vibrato_rate": 9.5},
    ),
    InstrumentSpec(
        "pizzicato_strings", "拨奏弦乐", "Pizzicato Strings", "strings", 45, None, "arpeggio", (45, 81), "#f0abb0",
        ("弦乐拨奏", "pizz", "pizzicato"),
        {"wave": "triangle", "harmonics": [1, 0.55, 0.25, 0.1], "attack": 0.003, "decay": 0.15, "sustain": 0.05, "release": 0.08, "cutoff": 2200, "cutoff_end": 750},
    ),

    # --- 5. Woodwinds ---
    InstrumentSpec(
        "flute", "长笛", "Flute", "woodwind", 73, 7, "lead", (60, 96), "#82cfb7",
        ("横笛", "竹笛替代", "concert flute"),
        {"wave": "sine", "harmonics": [1, 0.12, 0.18], "attack": 0.05, "decay": 0.12, "sustain": 0.80, "release": 0.14, "cutoff": 3400, "vibrato": 6, "vibrato_rate": 5.2, "noise_mix": 0.05},
    ),
    InstrumentSpec(
        "piccolo", "短笛", "Piccolo", "woodwind", 72, None, "lead_high", (74, 102), "#98e0c9",
        ("高音笛",),
        {"wave": "sine", "harmonics": [1, 0.16, 0.22], "attack": 0.03, "decay": 0.10, "sustain": 0.78, "release": 0.12, "cutoff": 4800, "vibrato": 7, "vibrato_rate": 5.8, "noise_mix": 0.06},
    ),
    InstrumentSpec(
        "oboe", "双簧管", "Oboe", "woodwind", 68, None, "lead", (58, 88), "#6cc2a7",
        ("双簧",),
        {"wave": "sawtooth", "harmonics": [1, 0.75, 0.82, 0.45, 0.3], "attack": 0.04, "decay": 0.12, "sustain": 0.76, "release": 0.12, "cutoff": 2700, "q": 2.4, "vibrato": 7, "vibrato_rate": 5.0},
    ),
    InstrumentSpec(
        "clarinet", "单簧管", "Clarinet", "woodwind", 71, None, "lead", (50, 86), "#76c9be",
        ("黑管", "竖笛"),
        {"wave": "square", "harmonics": [1, 0.08, 0.55, 0.06, 0.28], "attack": 0.035, "decay": 0.12, "sustain": 0.82, "release": 0.12, "cutoff": 2300, "vibrato": 5, "vibrato_rate": 4.8},
    ),
    InstrumentSpec(
        "bassoon", "巴松", "Bassoon", "woodwind", 70, None, "low_bowed", (34, 67), "#59a890",
        ("大管",),
        {"wave": "sawtooth", "harmonics": [1, 0.7, 0.48, 0.22], "attack": 0.045, "decay": 0.14, "sustain": 0.76, "release": 0.14, "cutoff": 1200, "q": 1.8},
    ),
    InstrumentSpec(
        "alto_sax", "中音萨克斯", "Alto Sax", "woodwind", 65, None, "lead", (49, 80), "#90d8b2",
        ("萨克斯", "中音萨", "sax", "saxophone"),
        {"wave": "sawtooth", "harmonics": [1, 0.68, 0.45, 0.34, 0.2], "attack": 0.035, "decay": 0.16, "sustain": 0.76, "release": 0.12, "cutoff": 2500, "q": 1.6, "vibrato": 9, "vibrato_rate": 5.2, "noise_mix": 0.04},
    ),
    InstrumentSpec(
        "tenor_sax", "次中音萨克斯", "Tenor Sax", "woodwind", 66, None, "lead", (44, 75), "#75bd99",
        ("次中萨克斯", "爵士萨克斯", "tenor saxophone"),
        {"wave": "sawtooth", "harmonics": [1, 0.72, 0.5, 0.3, 0.16], "attack": 0.04, "decay": 0.18, "sustain": 0.78, "release": 0.14, "cutoff": 1950, "q": 1.8, "vibrato": 10, "vibrato_rate": 4.9, "noise_mix": 0.05},
    ),
    InstrumentSpec(
        "pan_flute", "排箫", "Pan Flute", "woodwind", 75, None, "lead", (60, 88), "#9de4d1",
        ("排笛", "安第斯排箫"),
        {"wave": "sine", "harmonics": [1, 0.18, 0.12], "attack": 0.06, "decay": 0.14, "sustain": 0.74, "release": 0.18, "cutoff": 2800, "vibrato": 5, "vibrato_rate": 4.6, "noise_mix": 0.10},
    ),
    InstrumentSpec(
        "shakuhachi", "尺八", "Shakuhachi", "woodwind", 77, None, "lead", (57, 84), "#6cb8a4",
        ("箫", "洞箫", "中国箫"),
        {"wave": "sine", "harmonics": [1, 0.25, 0.16, 0.08], "attack": 0.07, "decay": 0.16, "sustain": 0.72, "release": 0.20, "cutoff": 2500, "vibrato": 8, "vibrato_rate": 4.4, "noise_mix": 0.14},
    ),
    InstrumentSpec(
        "harmonica", "口琴", "Harmonica", "woodwind", 22, None, "lead", (60, 84), "#86d6cb",
        ("布鲁斯口琴", "复音口琴"),
        {"wave": "square", "harmonics": [1, 0.55, 0.42, 0.28], "attack": 0.025, "decay": 0.12, "sustain": 0.78, "release": 0.10, "cutoff": 2900, "q": 2.0, "vibrato": 9, "vibrato_rate": 5.5},
    ),

    # --- 6. Brass ---
    InstrumentSpec(
        "trumpet", "小号", "Trumpet", "brass", 56, None, "lead", (55, 84), "#e3a066",
        ("小喇叭",),
        {"wave": "sawtooth", "attack": 0.03, "decay": 0.14, "sustain": 0.78, "release": 0.10, "cutoff": 3600, "cutoff_end": 2500, "q": 1.6, "vibrato": 5, "vibrato_rate": 5.2},
    ),
    InstrumentSpec(
        "trombone", "长号", "Trombone", "brass", 57, None, "low_bowed", (40, 70), "#d48d53",
        ("拉管",),
        {"wave": "sawtooth", "attack": 0.045, "decay": 0.16, "sustain": 0.80, "release": 0.12, "cutoff": 2100, "cutoff_end": 1450, "q": 1.5},
    ),
    InstrumentSpec(
        "french_horn", "圆号", "French Horn", "brass", 60, None, "pad", (41, 74), "#c9854d",
        ("法国号",),
        {"wave": "sawtooth", "attack": 0.065, "decay": 0.18, "sustain": 0.82, "release": 0.18, "cutoff": 1450, "cutoff_end": 1000, "detune": 5},
    ),
    InstrumentSpec(
        "tuba", "大号", "Tuba", "brass", 58, None, "bass", (28, 55), "#b5723e",
        ("低音大号",),
        {"wave": "sawtooth", "attack": 0.05, "decay": 0.18, "sustain": 0.76, "release": 0.14, "cutoff": 760, "cutoff_end": 460},
    ),
    InstrumentSpec(
        "brass_section", "铜管组", "Brass Section", "brass", 61, None, "chord_comp", (48, 79), "#f0af75",
        ("铜管合奏", "交响铜管"),
        {"wave": "sawtooth", "attack": 0.035, "decay": 0.16, "sustain": 0.80, "release": 0.14, "cutoff": 3000, "cutoff_end": 1950, "detune": 11},
    ),
    InstrumentSpec(
        "synth_brass", "合成铜管", "Synth Brass", "brass", 62, None, "chord_comp", (48, 81), "#eb9652",
        ("复古铜管", "80s brass"),
        {"wave": "sawtooth", "attack": 0.025, "decay": 0.22, "sustain": 0.70, "release": 0.16, "cutoff": 3400, "cutoff_end": 1200, "detune": 10, "q": 2.2},
    ),

    # --- 7. Synth & Choir ---
    InstrumentSpec(
        "pad", "合成器 Pad", "Warm Pad", "synth", 89, 8, "pad", (48, 81), "#7da3ef",
        ("温暖铺底", "氛围铺底", "warm pad"),
        {"wave": "triangle", "harmonics": [1, 0.37, 0.1, 0.12], "attack": 0.22, "decay": 0.30, "sustain": 0.84, "release": 0.35, "cutoff": 1500, "detune": 12},
    ),
    InstrumentSpec(
        "synth_lead_square", "方波主音", "Square Lead", "synth", 80, None, "lead", (55, 88), "#6892e8",
        ("方波", "8bit", "chiptune", "square lead"),
        {"wave": "square", "attack": 0.008, "decay": 0.16, "sustain": 0.74, "release": 0.10, "cutoff": 3200, "detune": 6, "vibrato": 4, "vibrato_rate": 5.5},
    ),
    InstrumentSpec(
        "synth_lead_saw", "锯齿波主音", "Sawtooth Lead", "synth", 81, None, "lead", (55, 88), "#8cb0f5",
        ("锯齿波", "电音主音", "edm lead", "saw lead"),
        {"wave": "sawtooth", "attack": 0.01, "decay": 0.18, "sustain": 0.78, "release": 0.12, "cutoff": 3800, "detune": 14, "q": 2.0},
    ),
    InstrumentSpec(
        "synth_strings", "合成弦乐", "Synth Strings", "synth", 50, None, "pad", (48, 84), "#7094de",
        ("电子弦乐",),
        {"wave": "sawtooth", "attack": 0.16, "decay": 0.25, "sustain": 0.85, "release": 0.28, "cutoff": 2200, "detune": 14},
    ),
    InstrumentSpec(
        "choir_aahs", "人声合唱", "Choir Aahs", "synth", 52, None, "pad", (48, 79), "#9db9f7",
        ("圣歌合唱", "女声合唱", "choir", "aahs"),
        {"wave": "sine", "harmonics": [1, 0.42, 0.26, 0.12], "attack": 0.20, "decay": 0.22, "sustain": 0.84, "release": 0.30, "cutoff": 1800, "detune": 12, "vibrato": 6, "vibrato_rate": 4.8},
    ),

    # --- 8. Chromatic Percussion ---
    InstrumentSpec(
        "celesta", "钢片琴", "Celesta", "percussion", 8, None, "arpeggio", (60, 96), "#b8cf72",
        ("钢片",),
        {"wave": "sine", "harmonics": [1, 0.18, 0.06], "attack": 0.004, "decay": 0.38, "sustain": 0.06, "release": 0.20, "cutoff": 4200},
    ),
    InstrumentSpec(
        "glockenspiel", "钟琴", "Glockenspiel", "percussion", 9, None, "lead_high", (72, 100), "#cbe089",
        ("铁琴", "高音钟琴"),
        {"wave": "sine", "harmonics": [1, 0.08, 0.28, 0.04, 0.12], "attack": 0.002, "decay": 0.42, "sustain": 0.03, "release": 0.25, "cutoff": 5600},
    ),
    InstrumentSpec(
        "music_box", "八音盒", "Music Box", "percussion", 10, None, "arpeggio", (64, 93), "#d4e897",
        ("音乐盒",),
        {"wave": "sine", "harmonics": [1, 0.22, 0.12, 0.05], "attack": 0.002, "decay": 0.30, "sustain": 0.04, "release": 0.18, "cutoff": 4800},
    ),
    InstrumentSpec(
        "vibraphone", "颤音琴", "Vibraphone", "percussion", 11, None, "chord_comp", (53, 84), "#a8bf62",
        ("电颤琴", "爵士颤音琴", "vibes"),
        {"wave": "sine", "harmonics": [1, 0.16, 0.05], "attack": 0.004, "decay": 0.48, "sustain": 0.12, "release": 0.24, "cutoff": 3000, "vibrato": 8, "vibrato_rate": 5.0},
    ),
    InstrumentSpec(
        "marimba", "马林巴", "Marimba", "percussion", 12, None, "arpeggio", (45, 84), "#9bb356",
        ("木琴", "马林巴木琴"),
        {"wave": "triangle", "harmonics": [1, 0.20, 0.06], "attack": 0.003, "decay": 0.20, "sustain": 0.03, "release": 0.10, "cutoff": 1800, "cutoff_end": 750},
    ),
    InstrumentSpec(
        "tubular_bells", "管钟", "Tubular Bells", "percussion", 14, None, "low_bowed", (60, 79), "#c4d67c",
        ("教堂钟声", "排钟", "chimes"),
        {"wave": "sine", "harmonics": [1, 0.45, 0.32, 0.24, 0.16], "attack": 0.003, "decay": 0.65, "sustain": 0.08, "release": 0.35, "cutoff": 3800, "detune": 7},
    ),
    InstrumentSpec(
        "timpani", "定音鼓", "Timpani", "percussion", 47, None, "bass", (36, 57), "#8da34b",
        ("交响定音鼓",),
        {"wave": "sine", "harmonics": [1, 0.35, 0.14], "attack": 0.006, "decay": 0.35, "sustain": 0.04, "release": 0.18, "cutoff": 480, "cutoff_end": 220},
    ),

    # --- 9. Ethnic & World ---
    InstrumentSpec(
        "guzheng", "古筝", "Guzheng / Koto", "ethnic", 107, None, "arpeggio", (48, 84), "#c885d9",
        ("日本筝", "古琴", "国风", "中国民乐", "koto", "zheng"),
        {"wave": "triangle", "harmonics": [1, 0.68, 0.44, 0.24, 0.14], "attack": 0.003, "decay": 0.38, "sustain": 0.08, "release": 0.18, "cutoff": 3800, "cutoff_end": 1200, "q": 2.4},
    ),
    InstrumentSpec(
        "pipa", "琵琶", "Pipa / Shamisen", "ethnic", 106, None, "arpeggio", (48, 81), "#d696e6",
        ("三味线", "三弦", "国风", "shamisen"),
        {"wave": "sawtooth", "harmonics": [1, 0.62, 0.40, 0.22], "attack": 0.002, "decay": 0.16, "sustain": 0.05, "release": 0.08, "cutoff": 3200, "cutoff_end": 950, "q": 2.8},
    ),
    InstrumentSpec(
        "erhu", "二胡", "Erhu / Fiddle", "ethnic", 110, None, "lead", (62, 91), "#b572c7",
        ("民族拉弦", "京胡", "国风", "fiddle"),
        {"wave": "sawtooth", "harmonics": [1, 0.72, 0.48, 0.26], "attack": 0.055, "decay": 0.14, "sustain": 0.80, "release": 0.14, "cutoff": 2700, "q": 2.2, "vibrato": 16, "vibrato_rate": 5.6},
    ),
    InstrumentSpec(
        "sitar", "西塔琴", "Sitar", "ethnic", 104, None, "arpeggio", (48, 81), "#de9fed",
        ("印度西塔",),
        {"wave": "sawtooth", "attack": 0.004, "decay": 0.32, "sustain": 0.12, "release": 0.16, "cutoff": 3600, "cutoff_end": 1400, "q": 4.0, "detune": 8},
    ),
    InstrumentSpec(
        "banjo", "班卓琴", "Banjo", "ethnic", 105, None, "arpeggio", (48, 79), "#c490d1",
        ("乡村班卓",),
        {"wave": "triangle", "harmonics": [1, 0.75, 0.50, 0.30], "attack": 0.002, "decay": 0.14, "sustain": 0.04, "release": 0.06, "cutoff": 3600, "cutoff_end": 1100, "q": 2.2},
    ),
    InstrumentSpec(
        "kalimba", "卡林巴琴", "Kalimba", "ethnic", 108, None, "arpeggio", (60, 86), "#dfacf0",
        ("拇指琴",),
        {"wave": "sine", "harmonics": [1, 0.24, 0.08], "attack": 0.003, "decay": 0.26, "sustain": 0.05, "release": 0.12, "cutoff": 2600, "cutoff_end": 900},
    ),
    InstrumentSpec(
        "suona", "唢呐", "Suona / Shanai", "ethnic", 111, None, "lead", (60, 88), "#ab62bd",
        ("民族双簧", "芦笙", "国风", "shanai"),
        {"wave": "sawtooth", "harmonics": [1, 0.85, 0.76, 0.58, 0.36], "attack": 0.03, "decay": 0.12, "sustain": 0.84, "release": 0.10, "cutoff": 3800, "q": 2.2, "vibrato": 11, "vibrato_rate": 5.8},
    ),

    # --- 10. Drums & Vocal ---
    InstrumentSpec(
        "drums", "鼓组", "Drums", "rhythm_vocal", None, 9, "drums", (36, 51), "#78c58c",
        ("架子鼓", "打击乐", "percussion", "drum kit"),
        {"wave": "sine", "attack": 0.002},
        is_drum=True,
    ),
    InstrumentSpec(
        "vocal", "人声", "Vocal (DiffSinger)", "rhythm_vocal", None, None, "lead", (55, 81), "#eb88a8",
        ("歌姬", "diffsinger", "singing voice"),
        {"wave": "sine", "harmonics": [1, 0.35, 0.18, 0.08], "attack": 0.04, "decay": 0.14, "sustain": 0.82, "release": 0.14, "cutoff": 2800, "vibrato": 7, "vibrato_rate": 5.2},
        is_vocal=True,
    ),
)

CATEGORY_MAP: dict[str, InstrumentCategory] = {item.id: item for item in INSTRUMENT_CATEGORIES}
INSTRUMENT_MAP: dict[str, InstrumentSpec] = {item.id: item for item in INSTRUMENT_CATALOG}

_extra_roles = tuple(
    item.id for item in INSTRUMENT_CATALOG if not item.is_vocal and item.id not in LEGACY_ROLE_ORDER
)
PLAYABLE_ROLE_IDS: tuple[str, ...] = LEGACY_ROLE_ORDER + _extra_roles

LEGACY_INSTRUMENTS_TUPLE_MAP: dict[str, tuple[str, str, int | None, int | None]] = {
    role: (
        INSTRUMENT_MAP[role].zh_name,
        INSTRUMENT_MAP[role].en_name,
        INSTRUMENT_MAP[role].gm_program,
        INSTRUMENT_MAP[role].preferred_channel,
    )
    for role in PLAYABLE_ROLE_IDS
}

_PITCHED_SPECS_IN_ORDER: tuple[tuple[int, InstrumentSpec], ...] = tuple(
    (idx, spec) for idx, spec in enumerate(INSTRUMENT_CATALOG) if spec.gm_program is not None
)


def match_gm_program(program: int) -> tuple[str, bool]:
    """Match a General MIDI program (0..127) to the closest catalog instrument.

    Prefers: 1) exact GM program, 2) nearest inside the same 8-program GM family,
    3) global nearest pitched instrument. Returns ``(instrument_id, is_approximate)``.
    """
    for _, spec in _PITCHED_SPECS_IN_ORDER:
        if spec.gm_program == program:
            return spec.id, False

    target_family = program // 8
    same_family = [
        (idx, spec) for idx, spec in _PITCHED_SPECS_IN_ORDER if spec.gm_program // 8 == target_family
    ]
    pool = same_family if same_family else _PITCHED_SPECS_IN_ORDER
    _, best = min(pool, key=lambda item: (abs(item[1].gm_program - program), item[0]))
    return best.id, True


def grouped_role_prompt_map() -> dict[str, list[str]]:
    """Return playable instrument IDs grouped by category for concise LLM prompting."""
    grouped: dict[str, list[str]] = {}
    for category in INSTRUMENT_CATEGORIES:
        members = [spec.id for spec in INSTRUMENT_CATALOG if spec.category == category.id and not spec.is_vocal]
        if members:
            grouped[category.id] = members
    return grouped


def default_instrument_preferences() -> dict[str, list[str]]:
    return {
        "favorites": list(DEFAULT_FAVORITE_INSTRUMENTS),
        "hidden": [],
        "recent": [],
    }


def _dedupe_instrument_list(raw: object, field_name: str, *, limit: int | None = None) -> list[str]:
    if not isinstance(raw, list):
        raise ValueError(f"{field_name} 必须是乐器 ID 列表。")
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str) or item not in INSTRUMENT_MAP:
            raise ValueError(f"{field_name} 包含无效的乐器 ID：{item!r}。")
        if item not in seen:
            seen.add(item)
            cleaned.append(item)
    if limit is not None:
        cleaned = cleaned[:limit]
    return cleaned


def normalize_instrument_preferences(
    payload: object,
    current: dict[str, list[str]] | None = None,
) -> dict[str, list[str]]:
    """Validate and normalize instrument UI preferences (favorites, hidden, recent)."""
    if not isinstance(payload, dict):
        raise ValueError("乐器偏好设置必须是 JSON 对象。")
    if payload.get("reset") is True:
        return default_instrument_preferences()

    allowed_keys = {"favorites", "hidden", "recent", "reset"}
    unexpected = set(payload) - allowed_keys
    if unexpected:
        raise ValueError(f"乐器偏好包含不支持的字段：{', '.join(sorted(unexpected))}。")

    base = default_instrument_preferences() if current is None else {
        "favorites": list(current.get("favorites", DEFAULT_FAVORITE_INSTRUMENTS)),
        "hidden": list(current.get("hidden", [])),
        "recent": list(current.get("recent", [])),
    }

    favorites = (
        _dedupe_instrument_list(payload["favorites"], "favorites")
        if "favorites" in payload
        else base["favorites"]
    )
    hidden = (
        _dedupe_instrument_list(payload["hidden"], "hidden")
        if "hidden" in payload
        else base["hidden"]
    )
    recent = (
        _dedupe_instrument_list(payload["recent"], "recent", limit=MAX_RECENT_INSTRUMENTS)
        if "recent" in payload
        else base["recent"]
    )

    hidden_set = set(hidden)
    visible_pitched = [
        spec.id
        for spec in INSTRUMENT_CATALOG
        if not spec.is_drum and not spec.is_vocal and spec.id not in hidden_set
    ]
    if not visible_pitched:
        raise ValueError("至少保留一种可见的旋律乐器。")

    return {
        "favorites": favorites,
        "hidden": hidden,
        "recent": recent,
    }


def serialize_instrument_catalog(prefs: dict[str, list[str]]) -> dict[str, Any]:
    """Build the full GET /api/instruments payload."""
    return {
        "categories": [asdict(category) for category in INSTRUMENT_CATEGORIES],
        "instruments": [spec.to_dict() for spec in INSTRUMENT_CATALOG],
        "preferences": {
            "favorites": list(prefs.get("favorites", [])),
            "hidden": list(prefs.get("hidden", [])),
            "recent": list(prefs.get("recent", [])),
        },
        "limits": {
            "max_pitched_tracks": 15,
            "max_drum_tracks": 1,
        },
    }
