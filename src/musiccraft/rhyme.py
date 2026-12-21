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

    def _open(self):
        db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        return closing(db)

    def _rows(self, sql, args=()):
        with self._open() as db:
            return [dict(row) for row in db.execute(sql, args)]

    def _entries_for_chars(self, db, chars: list[str]) -> list[dict]:
        if not chars:
            return []
        placeholders = ",".join("?" * len(chars))
        return [
            dict(row)
            for row in db.execute(
                f"""
                SELECT e.char, e.rhyme_id, e.tone, d.name AS rhyme_name
                FROM entries e JOIN departments d ON d.id = e.rhyme_id
                WHERE e.char IN ({placeholders})
                """,
                chars,
            )
        ]

    def departments(self):
        rows = self._rows("SELECT id, name, finals FROM departments ORDER BY id")
        return [{**row, "finals": json.loads(row["finals"])} for row in rows]

    def source(self):
        rows = self._rows("SELECT * FROM source")
        if not rows:
            raise sqlite3.DatabaseError("韵书缺少来源元数据。")
        return rows[0]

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
        chars_in_lines = [HAN.findall(line)[-1] for line in lines]
        unique_chars = list(dict.fromkeys(chars_in_lines))
        groups_by_char: dict[str, set[str]] = {char: set() for char in unique_chars}
        if unique_chars:
            if "entries" in self.__dict__:
                for char in unique_chars:
                    groups_by_char[char] = {entry["rhyme_id"] for entry in self.entries(char=char)}
            else:
                with self._open() as db:
                    for row in self._entries_for_chars(db, unique_chars):
                        groups_by_char[row["char"]].add(row["rhyme_id"])
        endings = [
            {"line": line, "char": char, "rhyme_ids": sorted(groups_by_char[char])}
            for line, char in zip(lines, chars_in_lines)
        ]
        shared = set.intersection(*(set(item["rhyme_ids"]) for item in endings)) if len(endings) >= 2 else set()
        return {"endings": endings, "common_rhyme_ids": sorted(shared)}

    def prompt_context(self, text):
        if not self.path.is_file() or not re.search(r"押韵|韵脚|新韵|同韵|平仄|韵部|歌词", text):
            return None
        # Only pass bounded local reference data, never the HTML or source annotations.
        quoted = "".join(re.findall(r'[「『“‘"]([^」』”’"\n]{1,80})[」』”’"]', text))
        chars = list(dict.fromkeys(HAN.findall(quoted or text)))[:20]
        with self._open() as db:
            dept_rows = db.execute("SELECT id, name, finals FROM departments ORDER BY id").fetchall()
            departments = [{**dict(row), "finals": json.loads(row["finals"])} for row in dept_rows]
            names = {row["id"]: row["name"] for row in departments}
            candidates_sets: dict[str, set[tuple[str, int]]] = {char: set() for char in chars}
            for row in self._entries_for_chars(db, chars):
                candidates_sets[row["char"]].add((row["rhyme_name"], row["tone"]))
            candidates = {char: sorted(pairs) for char, pairs in candidates_sets.items()}
            explicit_examples = {}
            for rhyme_id, name in names.items():
                if name in text:
                    rows = db.execute(
                        "SELECT DISTINCT char FROM entries WHERE rhyme_id = ? ORDER BY tone, char LIMIT 40",
                        (rhyme_id,),
                    ).fetchall()
                    explicit_examples[name] = "".join(row["char"] for row in rows)
        return {
            "departments": departments,
            "character_candidates": candidates,
            "explicit_rhyme_examples": explicit_examples,
        }
