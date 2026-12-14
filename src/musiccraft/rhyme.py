"""Read-only access to the locally imported 中华新韵 dataset."""

import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af]")


def data_dir() -> Path:
    return Path(os.getenv("MUSICCRAFT_RHYME_DIR", "data/rhyme")).expanduser().resolve()


class RhymeBook:
    def __init__(self, path: Path):
        self.path = path

    def _rows(self, sql, args=()):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(sql, args)]

    def departments(self):
        rows = self._rows("SELECT id, name, finals FROM departments ORDER BY id")
        return [{**row, "finals": json.loads(row["finals"])} for row in rows]

    def source(self):
        return self._rows("SELECT * FROM source")[0]

    def entries(self, *, char=None, rhyme_id=None):
        field, value = ("e.char", char) if char is not None else ("e.rhyme_id", rhyme_id)
        rows = self._rows(f"""
            SELECT e.*, d.name AS rhyme_name FROM entries e JOIN departments d ON d.id = e.rhyme_id
            WHERE {field} = ? ORDER BY e.rhyme_id, e.tone, e.char
        """, (value,))
        return [{**row, "notes": json.loads(row["notes"]), "sections": json.loads(row["sections"]),
                 "pingze": "平" if row["tone"] <= 2 else "仄"} for row in rows]

    def check(self, text):
        lines = [line for line in (part.strip() for part in re.split(r"[\r\n。！？；，,.!?;]+", text)) if HAN.search(line)]
        endings = []
        groups_by_char = {}
        for line in lines:
            char = HAN.findall(line)[-1]
            if char not in groups_by_char:
                groups_by_char[char] = sorted({entry["rhyme_id"] for entry in self.entries(char=char)})
            endings.append({"line": line, "char": char, "rhyme_ids": groups_by_char[char]})
        shared = set.intersection(*(set(item["rhyme_ids"]) for item in endings)) if len(endings) >= 2 else set()
        return {"endings": endings, "common_rhyme_ids": sorted(shared)}

    def prompt_context(self, text):
        if not self.path.is_file() or not re.search(r"押韵|韵脚|新韵|同韵|平仄|韵部|歌词", text):
            return None
        # Only pass bounded local reference data, never the HTML or source annotations.
        departments = self.departments()
        names = {row["id"]: row["name"] for row in departments}
        quoted = "".join(re.findall(r'[「『“‘"]([^」』”’"\n]{1,80})[」』”’"]', text))
        chars = list(dict.fromkeys(HAN.findall(quoted or text)))[:20]
        candidates = {char: sorted({(row["rhyme_name"], row["tone"]) for row in self.entries(char=char)}) for char in chars}
        return {"departments": departments, "character_candidates": candidates,
                "explicit_rhyme_examples": {name: "".join(dict.fromkeys(row["char"] for row in self.entries(rhyme_id=rhyme_id)))[:40]
                                            for rhyme_id, name in names.items() if name in text}}
