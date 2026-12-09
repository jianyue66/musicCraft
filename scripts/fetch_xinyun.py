"""Download and import the fourteen-rhyme transcription for local use."""

import argparse
import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from urllib.robotparser import RobotFileParser

from musiccraft.rhyme import HAN, data_dir

SOURCE = "https://dockerian.github.io/poetry/gelv/html/xinyun.html"
AGENT = "musicCraft-RhymeImporter"
NAMES = "一麻 二波 三皆 四开 五微 六豪 七尤 八寒 九文 十唐 十一庚 十二齐 十三支 十四姑".split()
FINALS = "a ia ua;o e uo;ie üe;ai uai;ei ui;ao iao;ou iu;an ian uan üan;en in un ün;ang iang uang;eng ing ong iong;i er ü;-i;u".split(";")
TONES = {name: i for i, name in enumerate(("阴平", "阳平", "上声", "去声"), 1)}
GROUP = re.compile(r"[★✩][【〖](阴平|阳平|上声|去声)(入声)?[】〗]")
TOKEN = re.compile(r"（[^）]*）|\([^)]*\)|〔[^〕]*〕|" + HAN.pattern)


class SourceParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.block = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        header = re.fullmatch(r"yb(\d{2})-[a-z]+", attrs.get("id", "")) if tag == "h3" else None
        if header or (tag == "p" and attrs.get("class") == "yunzi"):
            self.block = tag
            self.section = header[1] if header else None
            self.text = []

    def handle_data(self, data):
        if self.block:
            self.text.append(data)

    def handle_endtag(self, tag):
        if tag == self.block:
            self.rows.append((self.section, "".join(self.text).strip()))
            self.block = None


def parse(raw):
    parser = SourceParser()
    parser.feed(raw.decode("utf-8-sig"))
    seen = []
    observed = defaultdict(set)
    entries = defaultdict(lambda: (set(), set()))
    for section, text in parser.rows:
        if section is not None:
            rhyme_id, tone = section, None
            index = int(section) - 1
            if not 0 <= index < len(NAMES) or not re.sub(r"\s+", "", text).startswith(NAMES[index]):
                raise ValueError(f"意外的韵部标题：{text}")
            seen.append(section)
            continue
        group = GROUP.fullmatch(text)
        if group:
            tone = TONES[group[1]]
            label = group[1] + (group[2] or "")
            continue
        if not seen or tone is None:
            raise ValueError("韵字位于声调分组之外。")
        char = None
        for match in TOKEN.finditer(text):
            token = match[0]
            if HAN.fullmatch(token):
                char = token
                entries[(char, rhyme_id, tone)][0].add(label)
                observed[rhyme_id].add(tone)
            elif char:
                entries[(char, rhyme_id, tone)][1].add(token[1:-1])
    expected = [f"{index:02}" for index in range(1, 15)]
    if seen != expected or any(observed[key] != set(TONES.values()) for key in expected) or len(entries) < 4000:
        raise ValueError("来源未包含完整的十四韵及声调数据，未更新词库。")
    departments = [{"id": key, "name": name, "finals": finals.split()}
                   for key, name, finals in zip(expected, NAMES, FINALS)]
    return departments, [{"char": char, "rhyme_id": key, "tone": tone,
                          "sections": sorted(sections), "notes": sorted(notes)}
                         for (char, key, tone), (sections, notes) in sorted(entries.items())]


def fetch(url):
    with urlopen(Request(url, headers={"User-Agent": AGENT}), timeout=20) as response:
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("来源页面过大。")
    return raw


def download():
    try:
        robots = fetch("https://dockerian.github.io/robots.txt")
    except HTTPError as error:
        if error.code != 404:
            raise
    else:
        rules = RobotFileParser()
        rules.parse(robots.decode("utf-8").splitlines())
        if not rules.can_fetch(AGENT, SOURCE):
            raise ValueError("来源的 robots.txt 不允许抓取该页面。")
    return fetch(SOURCE)


def publish(output, raw):
    departments, entries = parse(raw)
    digest = hashlib.sha256(raw).hexdigest()
    raw_path = output / "raw" / f"{digest}.html"
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    raw_path.write_bytes(raw)
    source = {"url": SOURCE, "title": "中华新韵（十四韵）网页转录", "sha256": digest,
              "retrieved_at": datetime.now(timezone.utc).isoformat(), "raw_path": str(raw_path.relative_to(output))}
    with NamedTemporaryFile(dir=output, delete=False) as temporary:
        temp_path = Path(temporary.name)
    try:
        with closing(sqlite3.connect(temp_path)) as db, db:
            db.executescript("""
                CREATE TABLE source (url TEXT, title TEXT, sha256 TEXT, retrieved_at TEXT, raw_path TEXT);
                CREATE TABLE departments (id TEXT PRIMARY KEY, name TEXT, finals TEXT);
                CREATE TABLE entries (char TEXT, rhyme_id TEXT REFERENCES departments(id), tone INTEGER,
                    sections TEXT, notes TEXT, PRIMARY KEY (char, rhyme_id, tone));
                CREATE INDEX entries_rhyme ON entries(rhyme_id, tone, char);
            """)
            db.execute("INSERT INTO source VALUES (:url, :title, :sha256, :retrieved_at, :raw_path)", source)
            db.executemany("INSERT INTO departments VALUES (?, ?, ?)",
                           [(row["id"], row["name"], json.dumps(row["finals"], ensure_ascii=False)) for row in departments])
            db.executemany("INSERT INTO entries VALUES (?, ?, ?, ?, ?)",
                           [(row["char"], row["rhyme_id"], row["tone"], json.dumps(row["sections"], ensure_ascii=False),
                             json.dumps(row["notes"], ensure_ascii=False)) for row in entries])
        temp_path.replace(output / "xinyun.sqlite3")
    finally:
        temp_path.unlink(missing_ok=True)
    snapshot = {"schema_version": 1, "source": source, "departments": departments, "entries": entries}
    (output / "xinyun.json").write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"十四韵：{len(departments)} 部，{len({row['char'] for row in entries})} 字，{len(entries)} 条归类。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="验证现有数据库所用的原始快照")
    args = parser.parse_args()
    output = data_dir()
    if args.check:
        from musiccraft.rhyme import RhymeBook

        source = RhymeBook(output / "xinyun.sqlite3").source()
        raw = (output / source["raw_path"]).read_bytes()
        if hashlib.sha256(raw).hexdigest() != source["sha256"]:
            raise SystemExit("原始快照哈希不匹配。")
        departments, entries = parse(raw)
        book = RhymeBook(output / "xinyun.sqlite3")
        expected = {(entry["char"], entry["rhyme_id"], entry["tone"]): (entry["sections"], entry["notes"]) for entry in entries}
        stored = {(row["char"], row["rhyme_id"], row["tone"]): (row["sections"], row["notes"])
                  for department in departments for row in book.entries(rhyme_id=department["id"])}
        snapshot = json.loads((output / "xinyun.json").read_text(encoding="utf-8"))
        if (book.departments() != departments or stored != expected
                or snapshot != {"schema_version": 1, "source": source, "departments": departments, "entries": entries}):
            raise SystemExit("数据库或 JSON 与原始快照不一致。")
        print("原始快照哈希、SQLite 数据库及 JSON 一致性校验通过。")
    else:
        publish(output, download())
