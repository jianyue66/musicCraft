"""Local DiffSinger AI voice banks and vocal note settings."""

import json
import math
import re
import shutil
import stat
import tempfile
import uuid
import zipfile
from pathlib import Path, PurePosixPath

from pypinyin import lazy_pinyin, Style

MAX_VOICE_BYTES = 1024 * 1024 * 1024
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


def enforce_vocal_monophony(notes: list[dict]) -> list[dict]:
    """Ensure a vocal track is strictly monophonic: keep highest pitch on simultaneous starts, trim overlaps."""
    if len(notes) <= 1:
        return list(notes)
    ordered = sorted(
        notes,
        key=lambda n: (
            int(n["tick"]),
            -int(n["pitch"]),
            0 if (isinstance(n.get("vocal"), dict) and n["vocal"].get("lyric")) else 1,
            -int(n["duration"]),
        ),
    )
    deduped: list[dict] = []
    for note in ordered:
        if deduped and int(deduped[-1]["tick"]) == int(note["tick"]):
            continue
        deduped.append(dict(note))
    for i in range(len(deduped) - 1):
        curr = deduped[i]
        nxt = deduped[i + 1]
        max_dur = int(nxt["tick"]) - int(curr["tick"])
        if int(curr["duration"]) > max_dur:
            curr["duration"] = max(1, max_dur)
    return deduped


def normalize_ai_vocal_notes(
    notes: list[dict],
    *,
    bar_ticks: int,
    length_ticks: int,
    ppq: int = 480,
    min_tick: int = 0,
    max_end_tick: int | None = None,
) -> list[dict]:
    """Normalize AI-generated vocal notes: monophonic, eighth-grid aligned, duration in [ppq // 2, bar_ticks]."""
    min_dur = max(1, int(ppq) // 2)
    max_dur = max(min_dur, int(bar_ticks))
    end_limit = int(length_ticks) if max_end_tick is None else min(int(length_ticks), int(max_end_tick))
    step = min_dur
    first_tick = ((int(min_tick) + step - 1) // step) * step
    last_tick = ((end_limit - min_dur) // step) * step
    if not notes or first_tick > last_tick:
        return []

    normalized: list[dict] = []
    for note in notes:
        raw_tick = int(note["tick"])
        if raw_tick < min_tick or raw_tick >= end_limit:
            continue
        snapped = (raw_tick + step // 2) // step * step
        tick = max(first_tick, min(last_tick, snapped))
        dur = max(min_dur, min(max_dur, int(note["duration"]), end_limit - tick))
        normalized.append({
            **note,
            "pitch": max(0, min(127, int(note["pitch"]))),
            "tick": tick,
            "duration": dur,
            "velocity": max(1, min(127, int(note["velocity"]))),
        })

    ordered = sorted(
        normalized,
        key=lambda n: (
            n["tick"],
            -n["pitch"],
            0 if (isinstance(n.get("vocal"), dict) and n["vocal"].get("lyric")) else 1,
            -n["duration"],
        ),
    )
    deduped: list[dict] = []
    for note in ordered:
        if deduped and deduped[-1]["tick"] == note["tick"]:
            continue
        deduped.append(note)

    for i in range(len(deduped) - 1):
        gap = deduped[i + 1]["tick"] - deduped[i]["tick"]
        if deduped[i]["duration"] > gap:
            deduped[i]["duration"] = max(min_dur, gap)
    return deduped


def validate_vocal_tuning(tuning: object, *, error_cls: type[Exception] = ValueError) -> dict:
    if not isinstance(tuning, dict) or tuning.keys() - (TUNING_LIMITS.keys() | {"lyric", "pinyin", "pitch_envelope"}):
        raise error_cls("音符调音参数无效。")
    if "pitch_envelope" in tuning:
        envelope = tuning["pitch_envelope"]
        if (not isinstance(envelope, list) or len(envelope) != PITCH_ENVELOPE_SIZE
                or any(type(value) is not int or not -1200 <= value <= 1200 for value in envelope)):
            raise error_cls("音高包络必须包含 65 个 −1200 至 +1200 音分的整数。")
    lyric = tuning.get("lyric", "")
    if not isinstance(lyric, str) or len(lyric) > 100 or re.search(r"[\x00-\x1f\ud800-\udfff]", lyric):
        raise error_cls("歌词或音素无效。")
    pinyin = tuning.get("pinyin", "")
    if not isinstance(pinyin, str) or len(pinyin) > 100 or re.search(r"[\x00-\x1f\ud800-\udfff]", pinyin):
        raise error_cls("音符读音无效。")
    for field, (low, high) in TUNING_LIMITS.items():
        value = tuning.get(field, 0)
        if type(value) not in (float, int) or not math.isfinite(value) or not low <= value <= high:
            raise error_cls(f"{field} 必须在 {low}–{high} 之间。")
    return dict(tuning)


def validate_vocal(track):
    engine = track.get("voice_engine")
    if engine is not None and engine not in ("diffsinger", "synth"):
        raise ValueError("人声引擎必须是 diffsinger 或 synth。")
    bank = track.get("voice_bank")
    if bank is not None and (not isinstance(bank, str) or not VOICE_ID.fullmatch(bank)):
        raise ValueError("人声音源无效。")
    pitch = track.get("root_pitch", 60)
    if type(pitch) is not int or not 0 <= pitch <= 127:
        raise ValueError("基准音高必须是 0–127 的 MIDI 音高。")
    for note in track["notes"]:
        tuning = note.get("vocal")
        if tuning is None:
            continue
        validate_vocal_tuning(tuning)


class VoiceLibrary:
    def __init__(self, root: Path):
        self.root = root

    def manifest(self, bank):
        if not VOICE_ID.fullmatch(bank):
            return None
        path = self.root / bank / "bank.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_bytes())
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            return None
        has_diffsinger = data.get("engine") == "diffsinger" and isinstance(data.get("acoustic"), str)
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("id"), str)
            or not isinstance(data.get("name"), str)
            or not has_diffsinger
        ):
            return None
        if "dsdicts" not in data or "phonemes_dur_path" not in data or "txt_dicts" not in data:
            files_dir = self.root / bank / "files"
            if files_dir.is_dir():
                refreshed = parse_diffsinger_bank(files_dir)
                if refreshed:
                    data = {"id": data["id"], "name": data["name"], **refreshed}
                    try:
                        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                    except OSError:
                        pass
        return data

    def sample(self, bank, alias):
        return None

    def list(self):
        if not self.root.is_dir():
            return []
        items = []
        for path in sorted(self.root.iterdir()):
            bank = self.manifest(path.name)
            if not bank:
                continue
            phonemes = bank.get("phonemes") or []
            items.append({
                "id": bank["id"],
                "name": bank["name"],
                "engine": "diffsinger",
                "count": len(phonemes),
                "speakers": bank.get("speakers") or [],
                "languages": bank.get("languages") or [],
                "missing_speaker_embeds": bool(bank.get("missing_speaker_embeds", False)),
            })
        return items

    def delete(self, bank: str) -> bool:
        if not isinstance(bank, str) or not VOICE_ID.fullmatch(bank):
            return False
        target = self.root / bank
        if not target.is_dir():
            return False
        shutil.rmtree(target)
        return True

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
            ds_meta = parse_diffsinger_bank(samples_dir)
            if not ds_meta:
                raise ValueError("未找到有效的 OpenUtau DiffSinger（dsconfig.yaml + ONNX）声库。")
            bank = {
                "id": uuid.uuid4().hex,
                "name": name.strip()[:100] or "DiffSinger AI 音源",
                **ds_meta,
            }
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


ALLOWED_VOICE_SUFFIXES = {".wav", ".yaml", ".yml", ".onnx", ".txt", ".json", ".emb"}


def _extract(root, name, size, source):
    if not isinstance(name, str) or "\x00" in name:
        raise ValueError("音源路径无效。")
    path = PurePosixPath(name.replace("\\", "/"))
    if not path.parts or path.is_absolute() or ".." in path.parts or ":" in path.parts[0]:
        raise ValueError("音源包含无效路径。")
    if path.suffix.lower() not in ALLOWED_VOICE_SUFFIXES:
        _copy(source, None, size)
        return
    target = root.joinpath(*path.parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("xb") as output:
        _copy(source, output, size)


def _parse_yaml_scalar(value_str: str):
    if (value_str.startswith('"') and value_str.endswith('"')) or (value_str.startswith("'") and value_str.endswith("'")):
        return value_str[1:-1]
    lower = value_str.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
    try:
        return float(value_str) if "." in value_str else int(value_str)
    except ValueError:
        return value_str


def _simple_yaml_parse(content: str) -> dict:
    """Lightweight line-based YAML subset parser for dsconfig.yaml / dsdict.yaml."""
    result: dict = {}
    current_key: str | None = None
    for raw_line in content.splitlines():
        stripped = raw_line.split("#", 1)[0].strip()
        if not stripped:
            continue
        if stripped.startswith("- ") and current_key is not None:
            item = _parse_yaml_scalar(stripped[2:].strip())
            bucket = result.setdefault(current_key, [])
            if isinstance(bucket, list):
                bucket.append(item)
            continue
        if ":" in stripped:
            key, _, val = stripped.partition(":")
            key = key.strip()
            val = val.strip()
            if val:
                if val.startswith("[") and val.endswith("]"):
                    inner = [v.strip() for v in val[1:-1].split(",") if v.strip()]
                    result[key] = [_parse_yaml_scalar(v) for v in inner]
                else:
                    result[key] = _parse_yaml_scalar(val)
                current_key = None
            else:
                result[key] = []
                current_key = key
    return result


def _load_yaml_dict(path: Path) -> dict:
    try:
        content = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return {}
    try:
        import yaml  # type: ignore
        loaded = yaml.safe_load(content)
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return _simple_yaml_parse(content)


def _resolve_bank_file(base_dir: Path, root_resolved: Path, configured: object, patterns: list[str]) -> Path | None:
    if isinstance(configured, str) and configured.strip():
        candidate = (base_dir / configured.strip().replace("\\", "/")).resolve()
        if candidate.is_relative_to(root_resolved) and candidate.is_file():
            return candidate
    for pattern in patterns:
        for match in sorted(root_resolved.rglob("*")):
            if match.is_file() and re.fullmatch(pattern, match.name, re.IGNORECASE):
                resolved = match.resolve()
                if resolved.is_relative_to(root_resolved):
                    return resolved
    return None


def _discover_dsdicts(base_dir: Path, root_resolved: Path) -> dict[str, str]:
    """Discover OpenUtau DiffSinger per-language dsdict YAML files with dsdur/ priority."""
    result: dict[str, str] = {}
    pattern = re.compile(r"dsdict(?:-([a-z0-9_-]+))?\.ya?ml", re.IGNORECASE)
    for search_dir in (base_dir / "dsdur", base_dir, root_resolved):
        if not search_dir.is_dir():
            continue
        for match_path in sorted(search_dir.iterdir() if search_dir != root_resolved else search_dir.rglob("*")):
            if not match_path.is_file():
                continue
            m = pattern.fullmatch(match_path.name)
            if not m:
                continue
            resolved = match_path.resolve()
            if not resolved.is_relative_to(root_resolved):
                continue
            lang = (m.group(1) or "default").lower()
            result.setdefault(lang, resolved.relative_to(root_resolved).as_posix())
    return result


def _discover_txt_dicts(base_dir: Path, root_resolved: Path) -> dict[str, str]:
    """Discover OpenUtau standard dictionary-*.txt / dictionary.txt phoneme files."""
    result: dict[str, str] = {}
    pattern = re.compile(r"dictionary(?:-([a-z0-9_-]+))?\.txt", re.IGNORECASE)
    for search_dir in (base_dir / "files", base_dir, root_resolved):
        if not search_dir.is_dir():
            continue
        for match_path in sorted(search_dir.iterdir() if search_dir != root_resolved else search_dir.rglob("*")):
            if not match_path.is_file():
                continue
            m = pattern.fullmatch(match_path.name)
            if not m:
                continue
            resolved = match_path.resolve()
            if not resolved.is_relative_to(root_resolved):
                continue
            lang = (m.group(1) or "default").lower()
            result.setdefault(lang, resolved.relative_to(root_resolved).as_posix())
    return result


def _discover_diffsinger_submodels(base_dir: Path, root_resolved: Path) -> dict[str, str | None]:
    """Discover optional dsvariance / dsdur / dspitch ONNX sub-model paths."""
    out: dict[str, str | None] = {
        "linguistic_variance": None,
        "variance_model": None,
        "phonemes_variance_path": None,
        "linguistic_dur": None,
        "dur_model": None,
        "phonemes_dur_path": None,
        "linguistic_pitch": None,
        "pitch_model": None,
        "phonemes_pitch_path": None,
    }

    def _resolve_rel(cfg_dir: Path, value: object) -> str | None:
        if not isinstance(value, str) or not value.strip():
            return None
        candidate = (cfg_dir / value.strip().replace("\\", "/")).resolve()
        if candidate.is_relative_to(root_resolved) and candidate.is_file():
            return candidate.relative_to(root_resolved).as_posix()
        return None

    def _load_sub(subdir: str) -> tuple[Path | None, dict]:
        for fname in ("dsconfig.yaml", "dsconfig.yml"):
            cfg_path = base_dir / subdir / fname
            if cfg_path.is_file():
                resolved = cfg_path.resolve()
                if resolved.is_relative_to(root_resolved):
                    return resolved.parent, _load_yaml_dict(resolved)
        return None, {}

    var_dir, var_cfg = _load_sub("dsvariance")
    if var_dir and var_cfg:
        out["linguistic_variance"] = _resolve_rel(var_dir, var_cfg.get("linguistic"))
        out["variance_model"] = _resolve_rel(var_dir, var_cfg.get("variance"))
        out["phonemes_variance_path"] = _resolve_rel(var_dir, var_cfg.get("phonemes"))

    dur_dir, dur_cfg = _load_sub("dsdur")
    if dur_dir and dur_cfg:
        out["linguistic_dur"] = _resolve_rel(dur_dir, dur_cfg.get("linguistic"))
        out["dur_model"] = _resolve_rel(dur_dir, dur_cfg.get("dur"))
        out["phonemes_dur_path"] = _resolve_rel(dur_dir, dur_cfg.get("phonemes"))
        if not out["phonemes_variance_path"]:
            out["phonemes_variance_path"] = out["phonemes_dur_path"]

    pitch_dir, pitch_cfg = _load_sub("dspitch")
    if pitch_dir and pitch_cfg:
        out["linguistic_pitch"] = _resolve_rel(pitch_dir, pitch_cfg.get("linguistic"))
        out["pitch_model"] = _resolve_rel(pitch_dir, pitch_cfg.get("pitch"))
        out["phonemes_pitch_path"] = _resolve_rel(pitch_dir, pitch_cfg.get("phonemes"))

    return out


def parse_diffsinger_bank(root: Path) -> dict | None:
    """Scan an extracted voice bank directory for an OpenUtau DiffSinger ONNX voicebank."""
    root_resolved = root.resolve()
    configs = sorted(
        (p.resolve() for p in root_resolved.rglob("*") if p.is_file() and p.name.lower() in {"dsconfig.yaml", "dsconfig.yml"}),
        key=lambda p: (len(p.relative_to(root_resolved).parts), str(p)),
    )
    config_path = configs[0] if configs else None
    if config_path is None or not config_path.is_relative_to(root_resolved):
        return None
    data = _load_yaml_dict(config_path)
    if not data:
        return None

    base_dir = config_path.parent
    acoustic_path = _resolve_bank_file(
        base_dir, root_resolved, data.get("acoustic"), [r".*acoustic.*\.onnx", r"model\.onnx"]
    )
    if acoustic_path is None:
        return None
    vocoder_path = _resolve_bank_file(
        base_dir, root_resolved, data.get("vocoder"), [r".*vocoder.*\.onnx", r".*hifigan.*\.onnx"]
    )
    if vocoder_path is None and isinstance(data.get("vocoder"), str):
        voc_dir = (base_dir / data["vocoder"].strip().replace("\\", "/")).resolve()
        if voc_dir.is_dir() and voc_dir.is_relative_to(root_resolved):
            vocoder_path = next((p.resolve() for p in sorted(voc_dir.glob("*.onnx"))), None)

    dsdicts = _discover_dsdicts(base_dir, root_resolved)
    txt_dicts = _discover_txt_dicts(base_dir, root_resolved)
    dict_rel = dsdicts.get("zh") or dsdicts.get("default") or next(iter(dsdicts.values()), None)
    dict_path = (root_resolved / dict_rel).resolve() if dict_rel else _resolve_bank_file(
        base_dir, root_resolved, data.get("dsdict") or data.get("dict"), [r".*dsdict.*\.ya?ml"]
    )
    submodels = _discover_diffsinger_submodels(base_dir, root_resolved)
    phonemes_path = _resolve_bank_file(
        base_dir, root_resolved, data.get("phonemes"), [r"phonemes\.(json|txt|csv)"]
    )
    languages_path = _resolve_bank_file(
        base_dir, root_resolved, data.get("languages"), [r"languages\.json"]
    )
    zh_dict_rel = txt_dicts.get("zh")
    zh_dict_path = (root_resolved / zh_dict_rel).resolve() if zh_dict_rel else _resolve_bank_file(
        base_dir, root_resolved, None, [r"dictionary-zh\.txt"]
    )
    vocoder_cfg: dict = {}
    if vocoder_path is not None:
        vcfg_path = vocoder_path.parent / "vocoder.yaml"
        if vcfg_path.is_file() and vcfg_path.resolve().is_relative_to(root_resolved):
            vocoder_cfg = _load_yaml_dict(vcfg_path.resolve())

    phonemes: list[str] = []
    if isinstance(data.get("phonemes"), list):
        phonemes = [str(item) for item in data["phonemes"] if item]
    elif phonemes_path:
        try:
            if phonemes_path.suffix.lower() == ".json":
                ph_json = json.loads(phonemes_path.read_text(encoding="utf-8"))
                if isinstance(ph_json, dict):
                    phonemes = [str(k) for k in ph_json.keys()]
                elif isinstance(ph_json, list):
                    phonemes = [str(k) for k in ph_json]
            elif phonemes_path.suffix.lower() == ".txt":
                phonemes = [ln.strip() for ln in phonemes_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            pass
    elif dict_path:
        dict_data = _load_yaml_dict(dict_path)
        if isinstance(dict_data.get("phonemes"), list):
            phonemes = [str(item) for item in dict_data["phonemes"] if item]

    languages: list[str] = []
    if isinstance(data.get("languages"), list):
        languages = [str(x) for x in data["languages"]]
    elif languages_path:
        try:
            lang_json = json.loads(languages_path.read_text(encoding="utf-8"))
            if isinstance(lang_json, dict):
                languages = [str(k) for k in lang_json.keys()]
            elif isinstance(lang_json, list):
                languages = [str(k) for k in lang_json]
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            pass

    speakers = [str(s) for s in data.get("speakers", []) if s] if isinstance(data.get("speakers"), list) else []
    missing_speaker_embeds = False
    if speakers:
        found_any = False
        for spk in speakers:
            for suffix in (".emb", ""):
                cand = (base_dir / f"{spk}{suffix}").resolve()
                if cand.is_relative_to(root_resolved) and cand.is_file():
                    found_any = True
                    break
            if found_any:
                break
        missing_speaker_embeds = not found_any

    try:
        sample_rate = int(data.get("sample_rate") or vocoder_cfg.get("sample_rate") or 44100)
        hop_size = int(data.get("hop_size") or vocoder_cfg.get("hop_size") or 512)
        hidden_size = int(data.get("hidden_size", 256))
        max_depth = float(data.get("max_depth", 0.3))
    except (TypeError, ValueError):
        sample_rate, hop_size, hidden_size, max_depth = 44100, 512, 256, 0.3

    return {
        "engine": "diffsinger",
        "config_path": config_path.relative_to(root_resolved).as_posix(),
        "config_dir": config_path.parent.relative_to(root_resolved).as_posix(),
        "dict_path": dict_path.relative_to(root_resolved).as_posix() if dict_path else None,
        "dsdicts": dsdicts,
        "txt_dicts": txt_dicts,
        "phonemes_path": phonemes_path.relative_to(root_resolved).as_posix() if phonemes_path else None,
        "languages_path": languages_path.relative_to(root_resolved).as_posix() if languages_path else None,
        "zh_dict_path": zh_dict_path.relative_to(root_resolved).as_posix() if zh_dict_path else None,
        "acoustic": acoustic_path.relative_to(root_resolved).as_posix(),
        "vocoder": vocoder_path.relative_to(root_resolved).as_posix() if vocoder_path else None,
        **submodels,
        "sample_rate": sample_rate,
        "hop_size": hop_size,
        "hidden_size": hidden_size,
        "max_depth": max_depth,
        "speakers": speakers,
        "missing_speaker_embeds": missing_speaker_embeds,
        "phonemes": phonemes,
        "languages": languages,
        "samples": {},
    }
