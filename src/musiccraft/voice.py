"""Local UTAU sample banks and vocal note settings."""

import json
import math
import re
import stat
import tempfile
import uuid
import zipfile
from pathlib import Path, PurePosixPath

from pypinyin import lazy_pinyin, Style

MAX_VOICE_BYTES = 256 * 1024 * 1024
MAX_FILES = 10000
VOICE_ID = re.compile(r"[0-9a-f]{32}")
TUNING_LIMITS = {
    "cents": (-1200, 1200), "volume": (0, 200),
    "glide_in": (-1200, 1200), "glide_out": (-1200, 1200),
    "vibrato_depth": (0, 200), "vibrato_rate": (0, 12),
}
PITCH_ENVELOPE_SIZE = 65


def lyric_pinyin(lyric: str) -> str:
    return " ".join(lazy_pinyin(lyric, style=Style.NORMAL, v_to_u=True))


def validate_vocal(track):
    bank = track.get("voice_bank")
    if bank is not None and (not isinstance(bank, str) or not VOICE_ID.fullmatch(bank)):
        raise ValueError("人声音源无效。")
    pitch = track.get("root_pitch", 60)
    if type(pitch) is not int or not 0 <= pitch <= 127:
        raise ValueError("样本基准音高必须是 0–127 的 MIDI 音高。")
    for note in track["notes"]:
        tuning = note.get("vocal")
        if tuning is None:
            continue
        if not isinstance(tuning, dict) or tuning.keys() - (TUNING_LIMITS.keys() | {"lyric", "pinyin", "pitch_envelope"}):
            raise ValueError("音符调音参数无效。")
        if "pitch_envelope" in tuning:
            envelope = tuning["pitch_envelope"]
            if (not isinstance(envelope, list) or len(envelope) != PITCH_ENVELOPE_SIZE
                    or any(type(value) is not int or not -1200 <= value <= 1200 for value in envelope)):
                raise ValueError("音高包络必须包含 65 个 −1200 至 +1200 音分的整数。")
        lyric = tuning.get("lyric", "")
        if not isinstance(lyric, str) or len(lyric) > 100 or re.search(r"[\x00-\x1f\ud800-\udfff]", lyric):
            raise ValueError("歌词或音素无效。")
        pinyin = tuning.get("pinyin", "")
        if not isinstance(pinyin, str) or len(pinyin) > 100 or re.search(r"[\x00-\x1f\ud800-\udfff]", pinyin):
            raise ValueError("音符读音无效。")
        for field, (low, high) in TUNING_LIMITS.items():
            value = tuning.get(field, 0)
            if type(value) not in (float, int) or not low <= value <= high:
                raise ValueError(f"{field} 必须在 {low}–{high} 之间。")


class VoiceLibrary:
    def __init__(self, root: Path):
        self.root = root

    def manifest(self, bank):
        if not VOICE_ID.fullmatch(bank):
            return None
        path = self.root / bank / "bank.json"
        return json.loads(path.read_bytes()) if path.is_file() else None

    def sample(self, bank, alias):
        manifest = self.manifest(bank)
        sample = manifest["samples"].get(alias) if manifest else None
        if sample is None:
            return None
        root = (self.root / bank / "files").resolve()
        path = (root / sample["path"]).resolve()
        return path if path.is_relative_to(root) and path.is_file() else None

    def list(self):
        if not self.root.is_dir():
            return []
        return [{"id": bank["id"], "name": bank["name"], "count": len(bank["samples"]),
                 "default_alias": next(iter(bank["samples"]))}
                for path in sorted(self.root.iterdir()) if (bank := self.manifest(path.name))]

    def import_bank(self, stream, length, name, zipped):
        self.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.root) as temporary:
            staging = Path(temporary)
            samples_dir = staging / "files"
            samples_dir.mkdir()
            if zipped:
                archive_path = staging / "upload.zip"
                with archive_path.open("wb") as output:
                    _copy(stream, output, length)
                with zipfile.ZipFile(archive_path) as archive:
                    entries = archive.infolist()
                    if len(entries) > MAX_FILES or sum(entry.file_size for entry in entries) > MAX_VOICE_BYTES:
                        raise ValueError("解压后的音源超出大小或文件数量限制。")
                    for entry in entries:
                        if stat.S_ISLNK(entry.external_attr >> 16):
                            raise ValueError("音源不支持符号链接。")
                        if not entry.is_dir():
                            with archive.open(entry) as source:
                                _extract(samples_dir, entry.filename, entry.file_size, source)
                archive_path.unlink()
            else:
                header_size = int.from_bytes(stream.read(4), "big")
                if not 0 < header_size <= min(length - 4, 2 * 1024 * 1024):
                    raise ValueError("文件夹清单大小无效。")
                entries = json.loads(stream.read(header_size))
                if not isinstance(entries, list) or len(entries) > MAX_FILES:
                    raise ValueError("文件夹清单无效或文件过多。")
                remaining = length - 4 - header_size
                for entry in entries:
                    if not isinstance(entry, list) or len(entry) != 2:
                        raise ValueError("文件夹清单无效。")
                    path, size = entry
                    if type(size) is not int or not 0 <= size <= remaining:
                        raise ValueError("音源文件大小无效。")
                    _extract(samples_dir, path, size, stream)
                    remaining -= size
                if remaining:
                    raise ValueError("音源上传内容与清单不一致。")
            samples = _read_oto(samples_dir)
            if not samples:
                raise ValueError("未找到有效的 oto.ini 和对应的 WAV 音源。")
            bank = {"id": uuid.uuid4().hex, "name": name.strip()[:100] or "UTAU 音源", "samples": samples}
            (staging / "bank.json").write_text(json.dumps(bank, ensure_ascii=False), encoding="utf-8")
            staging.rename(self.root / bank["id"])
            return bank["id"]


def _copy(source, output, remaining):
    while remaining:
        chunk = source.read(min(remaining, 1024 * 1024))
        if not chunk:
            raise ValueError("音源上传不完整。")
        if output is not None:
            output.write(chunk)
        remaining -= len(chunk)


def _extract(root, name, size, source):
    if not isinstance(name, str) or "\x00" in name:
        raise ValueError("音源路径无效。")
    path = PurePosixPath(name.replace("\\", "/"))
    if not path.parts or path.is_absolute() or ".." in path.parts or ":" in path.parts[0]:
        raise ValueError("音源包含无效路径。")
    if path.name.lower() != "oto.ini" and path.suffix.lower() != ".wav":
        _copy(source, None, size)
        return
    target = root.joinpath(*path.parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("xb") as output:
        _copy(source, output, size)


def _read_oto(root):
    samples = {}
    for oto in sorted(path for path in root.rglob("*") if path.name.lower() == "oto.ini"):
        if oto.stat().st_size > 2 * 1024 * 1024:
            raise ValueError("oto.ini 文件过大。")
        raw = oto.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp932", errors="replace")
        wavs = {path.name.casefold(): path for path in oto.parent.iterdir() if path.suffix.lower() == ".wav"}
        for line in text.splitlines():
            filename, equal, values = line.partition("=")
            fields = values.split(",")
            wav = wavs.get(filename.strip().casefold())
            if not equal or len(fields) != 6 or wav is None or not wav.is_file():
                continue
            try:
                timings = [float(value.strip() or "0") for value in fields[1:]]
            except ValueError:
                continue
            if not all(math.isfinite(value) and abs(value) <= 60000 for value in timings):
                continue
            alias = fields[0].strip() or wav.stem
            if len(alias) > 100 or re.search(r"[\x00-\x1f\ud800-\udfff]", alias) or wav.stat().st_size > 16 * 1024 * 1024:
                continue
            with wav.open("rb") as source:
                header = source.read(12)
            if header[:4] != b"RIFF" or header[8:] != b"WAVE":
                continue
            samples.setdefault(alias, {"path": wav.relative_to(root).as_posix(), "oto": timings})
            if len(samples) > MAX_FILES:
                raise ValueError("音源音素数量过多。")
    return samples
