import io
import json
import stat
import threading
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from musiccraft.local_midi import LocalMidiClient
from musiccraft.projects import ProjectStore
from musiccraft.remote_planner import RemotePlanner
from musiccraft.server import WorkbenchServer
from musiccraft.voice import VoiceLibrary, lyric_pinyin, validate_vocal, validate_vocal_tuning


def _valid_wav_bytes() -> bytes:
    return b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x44\xac\x00\x00\x88\x58\x01\x00\x02\x00\x10\x00data\x00\x00\x00\x00"


def _folder_stream(entries: list[tuple[str, bytes]]) -> tuple[io.BytesIO, int]:
    manifest = json.dumps([[name, len(data)] for name, data in entries]).encode("utf-8")
    header = len(manifest).to_bytes(4, "big") + manifest
    payload = header + b"".join(data for _, data in entries)
    return io.BytesIO(payload), len(payload)


class VoiceLibraryTests(unittest.TestCase):
    def test_zip_and_folder_import_list_manifest_diffsinger(self):
        ds_cfg = "acoustic: acoustic.onnx\nvocoder: vocoder.onnx\nphonemes: phonemes.json\n"
        phonemes_json = '{"SP": 0, "zh/a": 1}'
        with TemporaryDirectory() as tmp:
            lib = VoiceLibrary(Path(tmp))

            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("voice/dsconfig.yaml", ds_cfg)
                zf.writestr("voice/acoustic.onnx", b"ac")
                zf.writestr("voice/vocoder.onnx", b"voc")
                zf.writestr("voice/phonemes.json", phonemes_json)
            raw_zip = buf.getvalue()
            bank_id = lib.import_bank(io.BytesIO(raw_zip), len(raw_zip), "ZipBank", zipped=True)

            stream, length = _folder_stream([
                ("folder/dsconfig.yaml", ds_cfg.encode("utf-8")),
                ("folder/acoustic.onnx", b"ac"),
                ("folder/vocoder.onnx", b"voc"),
                ("folder/phonemes.json", phonemes_json.encode("utf-8")),
            ])
            folder_id = lib.import_bank(stream, length, "FolderBank", zipped=False)

            listed = lib.list()
            self.assertEqual({item["id"] for item in listed}, {bank_id, folder_id})
            manifest = lib.manifest(bank_id)
            self.assertEqual(manifest["name"], "ZipBank")
            self.assertEqual(manifest["engine"], "diffsinger")
            self.assertIn("zh/a", manifest["phonemes"])
            self.assertIsNone(lib.sample(bank_id, "a"))

    def test_rejects_traversal_symlink_and_invalid_inputs(self):
        ds_cfg = b"acoustic: acoustic.onnx\nvocoder: vocoder.onnx\n"
        with TemporaryDirectory() as tmp:
            lib = VoiceLibrary(Path(tmp))

            # Zip path traversal
            z_trav = io.BytesIO()
            with zipfile.ZipFile(z_trav, "w") as zf:
                zf.writestr("../escape.onnx", b"ac")
                zf.writestr("dsconfig.yaml", ds_cfg)
            with self.assertRaisesRegex(ValueError, "无效路径"):
                lib.import_bank(io.BytesIO(z_trav.getvalue()), z_trav.tell(), "BadZip", zipped=True)

            # Zip symlink
            z_sym = io.BytesIO()
            with zipfile.ZipFile(z_sym, "w") as zf:
                info = zipfile.ZipInfo("dsconfig.yaml")
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(info, "/etc/passwd")
            with self.assertRaisesRegex(ValueError, "符号链接"):
                lib.import_bank(io.BytesIO(z_sym.getvalue()), z_sym.tell(), "SymlinkZip", zipped=True)

            # Folder traversal & absolute path
            for bad_path in ("../a.onnx", "/abs/a.onnx", "C:\\a.onnx"):
                stream, length = _folder_stream([(bad_path, b"ac"), ("dsconfig.yaml", ds_cfg)])
                with self.assertRaisesRegex(ValueError, "无效路径"):
                    lib.import_bank(stream, length, "BadFolder", zipped=False)

            # Missing dsconfig/ONNX fails cleanly
            stream, length = _folder_stream([("oto.ini", b"a.wav=a,0,0,0,0,0\n"), ("a.wav", _valid_wav_bytes())])
            with self.assertRaisesRegex(ValueError, "DiffSinger"):
                lib.import_bank(stream, length, "LegacyUtau", zipped=False)

    def test_corrupted_bank_json_does_not_crash_list_or_manifest(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_id = "0" * 32
            (root / bad_id).mkdir()
            (root / bad_id / "bank.json").write_text("{corrupt json", encoding="utf-8")

            bad_schema = "1" * 32
            (root / bad_schema).mkdir()
            (root / bad_schema / "bank.json").write_text(json.dumps({"id": bad_schema}), encoding="utf-8")

            lib = VoiceLibrary(root)
            self.assertIsNone(lib.manifest(bad_id))
            self.assertIsNone(lib.manifest(bad_schema))
            self.assertEqual(lib.list(), [])

    def test_validate_vocal_and_lyric_pinyin(self):
        self.assertTrue(lyric_pinyin("春风"))
        valid_track = {
            "role": "track-1",
            "instrument": "vocal",
            "voice_bank": "a" * 32,
            "root_pitch": 60,
            "notes": [
                {
                    "id": "n1",
                    "pitch": 60,
                    "tick": 0,
                    "duration": 480,
                    "velocity": 80,
                    "vocal": {
                        "lyric": "花",
                        "pinyin": "hua",
                        "cents": -50,
                        "volume": 100,
                        "pitch_envelope": [0] * 65,
                    },
                }
            ],
        }
        validate_vocal(valid_track)

        bad_bank = {**valid_track, "voice_bank": "invalid-id"}
        with self.assertRaises(ValueError):
            validate_vocal(bad_bank)

        bad_env = {
            **valid_track,
            "notes": [{**valid_track["notes"][0], "vocal": {"pitch_envelope": [0] * 64}}],
        }
        with self.assertRaises(ValueError):
            validate_vocal(bad_env)

        bad_cents = {
            **valid_track,
            "notes": [{**valid_track["notes"][0], "vocal": {"cents": 2000}}],
        }
        with self.assertRaises(ValueError):
            validate_vocal(bad_cents)

    def test_validate_vocal_tuning_standalone(self):
        class CustomError(Exception):
            pass

        self.assertEqual(
            validate_vocal_tuning({"lyric": "春", "cents": 25.0, "volume": 100}),
            {"lyric": "春", "cents": 25.0, "volume": 100},
        )
        with self.assertRaises(CustomError):
            validate_vocal_tuning({"bad_key": 1}, error_cls=CustomError)
        with self.assertRaises(CustomError):
            validate_vocal_tuning({"cents": float("nan")}, error_cls=CustomError)
        with self.assertRaises(CustomError):
            validate_vocal_tuning({"volume": 201}, error_cls=CustomError)

    def test_delete_voice_bank_unit_and_http(self):
        ds_cfg = "acoustic: acoustic.onnx\nvocoder: vocoder.onnx\n"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("voice/dsconfig.yaml", ds_cfg)
            zf.writestr("voice/acoustic.onnx", b"ac")
            zf.writestr("voice/vocoder.onnx", b"voc")
        raw_zip = buf.getvalue()

        with TemporaryDirectory() as tmp:
            lib = VoiceLibrary(Path(tmp))
            bank_id = lib.import_bank(io.BytesIO(raw_zip), len(raw_zip), "Bank1", zipped=True)
            self.assertTrue(lib.delete(bank_id))
            self.assertEqual(lib.list(), [])
            self.assertFalse(lib.delete(bank_id))
            self.assertFalse(lib.delete("not-a-valid-id"))

            http_bank_id = lib.import_bank(io.BytesIO(raw_zip), len(raw_zip), "Bank2", zipped=True)
            store = ProjectStore(":memory:")
            self.addCleanup(store.close)
            server = WorkbenchServer(
                ("127.0.0.1", 0), RemotePlanner.empty(), store, local_midi=LocalMidiClient(enabled=False)
            )
            server.voices = lib
            self.addCleanup(server.server_close)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(server.shutdown)
            url = f"http://127.0.0.1:{server.server_port}/api/voices/{http_bank_id}"

            with urlopen(Request(url, method="DELETE"), timeout=2) as res:
                self.assertEqual(res.status, 200)
                self.assertEqual(json.load(res), {"deleted": True})
            self.assertEqual(lib.list(), [])

            with self.assertRaises(HTTPError) as err:
                urlopen(Request(url, method="DELETE"), timeout=2)
            self.assertEqual(err.exception.code, 404)
