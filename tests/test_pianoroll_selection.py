import json
import subprocess
import unittest
from pathlib import Path


WEB_DIR = Path(__file__).resolve().parent.parent / "src" / "musiccraft" / "web"


def run_node_pianoroll_harness(script_body: str) -> dict:
    pianoroll_src = (WEB_DIR / "pianoroll.js").read_text(encoding="utf-8")
    harness = f"""
const vm = require("vm");
const elements = new Map();
function makeEl(id) {{
  const el = {{
    id,
    dataset: {{}},
    style: {{ setProperty() {{}} }},
    children: [],
    hidden: false,
    disabled: false,
    textContent: "",
    innerHTML: "",
    title: "",
    tabIndex: 0,
    offsetWidth: 40,
    offsetHeight: 22,
    scrollLeft: 0,
    scrollTop: 0,
    classList: {{
      _set: new Set(),
      add(...c) {{ c.forEach((x) => this._set.add(x)); }},
      remove(...c) {{ c.forEach((x) => this._set.delete(x)); }},
      toggle(c, force) {{
        if (force === undefined) {{
          if (this._set.has(c)) {{ this._set.delete(c); return false; }}
          this._set.add(c); return true;
        }}
        if (force) this._set.add(c); else this._set.delete(c);
        return !!force;
      }},
      contains(c) {{ return this._set.has(c); }},
    }},
    setAttribute() {{}},
    getAttribute() {{ return null; }},
    addEventListener() {{}},
    removeEventListener() {{}},
    hasPointerCapture() {{ return false; }},
    setPointerCapture() {{}},
    releasePointerCapture() {{}},
    getBoundingClientRect() {{ return {{ left: 0, top: 0, width: 1000, height: 800 }}; }},
    getClientRects() {{ return [{{}}]; }},
    replaceChildren(...kids) {{ this.children = kids; }},
    append(...kids) {{ this.children.push(...kids); }},
    querySelector() {{ return null; }},
    querySelectorAll() {{ return []; }},
    closest() {{ return null; }},
    focus() {{}},
  }};
  return el;
}}
const sandbox = {{
  Math, Number, String, Boolean, Array, Object, Set, Map, JSON,
  structuredClone: (v) => JSON.parse(JSON.stringify(v)),
  setTimeout, clearTimeout,
  ResizeObserver: class {{ observe() {{}} }},
  byId: (id) => {{
    if (!elements.has(id)) elements.set(id, makeEl(id));
    return elements.get(id);
  }},
  document: {{
    body: {{ classList: makeEl("body").classList }},
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {{}},
    createElement: (tag) => makeEl(tag),
  }},
  window: {{}},
  basePixelsPerQuarter: 60,
  pixelsPerQuarter: 60,
  basePitchRow: 22,
  zoom: 1,
  playheadTick: 0,
  selectedRange: undefined,
  loopRangeEnabled: false,
  noteClipboard: null,
  timelineDrag: null,
  trackDrag: undefined,
  localMidiHealth: null,
  infillSelectionKey: "",
  infillTrackSelection: new Set(),
  splitTrackRole: null,
  current: null,
  ticksPerBar: (meter, ppq) => meter[0] * ppq * 4 / meter[1],
  instrumentByTrack: (t) => t?.instrument ?? t?.role ?? "piano",
  isVocalTrack: (t) => (t?.instrument ?? t?.role) === "vocal",
  getInstrumentColor: () => "#b77bf0",
  getSelectedTrack: () => sandbox.current?.score?.tracks?.find((t) => t.role === sandbox.current.trackRole) ?? null,
  getSplitTrack: () => sandbox.current?.score?.tracks?.find((t) => t.role === sandbox.splitTrackRole) ?? null,
  hasPlayableNotes: () => true,
  renderScore: () => sandbox.__renderCount++,
  markScoreDirty: (label) => sandbox.__dirtyLabels.push(label),
  setPlaybackStatus: (msg) => sandbox.__statuses.push(msg),
  updateInfillPanel: () => {{}},
  clearVocalProperties: () => {{}},
  showVocalProperties: () => {{}},
  renderVocalNoteLabel: () => {{}},
  stopPlayback: () => {{}},
  startPlayback: () => {{}},
  __renderCount: 0,
  __dirtyLabels: [],
  __statuses: [],
}};
vm.createContext(sandbox);
vm.runInContext({json.dumps(pianoroll_src)}, sandbox);
vm.runInContext({json.dumps(script_body)}, sandbox);
process.stdout.write(JSON.stringify(sandbox.__result));
"""
    proc = subprocess.run(
        ["node", "-e", harness],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout)


class PianoRollSelectionTests(unittest.TestCase):
    def test_batch_move_clamps_as_a_group_and_preserves_intervals(self):
        result = run_node_pianoroll_harness("""
const notes = [
  { id: "p-1", pitch: 60, tick: 480, duration: 480, velocity: 80 },
  { id: "p-2", pitch: 64, tick: 960, duration: 480, velocity: 80 },
];
const snaps = notes.map((n) => ({ note: n, tick: n.tick, pitch: n.pitch, duration: n.duration }));
// Try dragging further left than minTick allows (-1000 -> clamped to -480) and way higher than 127 (+80 -> clamped to +63)
const res = applyBatchNoteMove(snaps, -1000, 80, 480, 1920, false);
__result = { res, notes };
""")
        self.assertTrue(result["res"]["moved"])
        self.assertEqual(result["res"]["deltaTick"], -480)
        self.assertEqual(result["res"]["deltaPitch"], 63)
        self.assertEqual(result["notes"][0]["tick"], 0)
        self.assertEqual(result["notes"][1]["tick"], 480)
        self.assertEqual(result["notes"][1]["pitch"] - result["notes"][0]["pitch"], 4)
        self.assertEqual(result["notes"][1]["pitch"], 127)

    def test_batch_resize_and_vocal_monophony_protection(self):
        result = run_node_pianoroll_harness("""
const track = {
  role: "vocal",
  name: "人声",
  instrument: "vocal",
  notes: [
    { id: "v-1", pitch: 60, tick: 0, duration: 960, velocity: 85, vocal: { lyric: "你" } },
    { id: "v-2", pitch: 62, tick: 480, duration: 480, velocity: 85, vocal: { lyric: "好" } },
    { id: "v-3", pitch: 64, tick: 480, duration: 480, velocity: 90, vocal: { lyric: "啊" } },
  ],
};
enforceMonophonyOnTrack(track, new Set(["v-3"]));
const snaps = track.notes.map((n) => ({ note: n, tick: n.tick, pitch: n.pitch, duration: n.duration }));
const resized = applyBatchNoteResize(snaps, "right", 240, 480, 1920, false);
__result = { notes: track.notes, resized };
""")
        self.assertTrue(result["resized"])
        # v-2 collided at tick 480 with preferred v-3, so v-2 dropped; v-1 trimmed to end at 480, then batch resized +240
        self.assertEqual([n["id"] for n in result["notes"]], ["v-1", "v-3"])
        self.assertEqual(result["notes"][0]["duration"], 720)
        self.assertEqual(result["notes"][1]["duration"], 720)

    def test_clipboard_copy_cut_cross_track_paste_and_duplicate(self):
        result = run_node_pianoroll_harness("""
current = {
  plan: { tempo: 120, meter: [4, 4], bars: 4 },
  trackRole: "vocal",
  score: {
    ppq: 480,
    length_ticks: 7680,
    tracks: [
      {
        role: "vocal",
        name: "主唱",
        instrument: "vocal",
        notes: [
          { id: "vocal-1", pitch: 64, tick: 480, duration: 480, velocity: 90, vocal: { lyric: "风", pinyin: "feng1" } },
          { id: "vocal-2", pitch: 67, tick: 960, duration: 480, velocity: 92, vocal: { lyric: "吹", pinyin: "chui1" } },
          { id: "vocal-3", pitch: 69, tick: 3840, duration: 480, velocity: 88, vocal: { lyric: "过", pinyin: "guo4" } },
        ],
      },
      {
        role: "piano",
        name: "钢琴",
        instrument: "piano",
        notes: [],
      },
    ],
  },
};
// 1. Select via timeline range fallback on vocal track and copy
selectedRange = [480, 1440];
const copied = copySelectionOrRange();
// 2. Switch active focus to piano track, move playhead to tick 1920 (bar 2), and paste cross-track
current.trackRole = "piano";
activeRollTrackRole = "piano";
playheadTick = 1920;
const pastedCross = pasteClipboardAtPlayhead();

// 3. Duplicate those newly selected piano notes immediately forward
const duplicated = duplicateSelectionOrRange();

// 4. Cut vocal-3 and paste back to piano at tick 7440 (partial truncation near 7680)
current.trackRole = "vocal";
activeRollTrackRole = "vocal";
selectedRange = undefined;
selectionTrackRole = "vocal";
selectedNoteIds = new Set(["vocal-3"]);
const cutOk = cutSelectionOrRange();
current.trackRole = "piano";
activeRollTrackRole = "piano";
playheadTick = 7440;
const pastedEnd = pasteClipboardAtPlayhead();

// 5. Cross-track move remaining vocal notes to a new/existing track? Test move back to vocal!
selectionTrackRole = "piano";
selectedNoteIds = new Set(current.score.tracks[1].notes.slice(0, 2).map((n) => n.id));
const movedBack = crossTrackTransferSelected("vocal", "move");

__result = {
  copied, pastedCross, duplicated, cutOk, pastedEnd, movedBack,
  vocalNotes: current.score.tracks[0].notes,
  pianoNotes: current.score.tracks[1].notes,
  dirtyLabels: __dirtyLabels,
};
""")
        self.assertTrue(result["copied"])
        self.assertTrue(result["pastedCross"])
        self.assertTrue(result["duplicated"])
        self.assertTrue(result["cutOk"])
        self.assertTrue(result["pastedEnd"])
        self.assertTrue(result["movedBack"])

        piano = result["pianoNotes"]
        # Pasted 2 (1920, 2400) + duplicated 2 (2880, 3360) + pastedEnd 1 (7440, dur 240) - 2 movedBack = 3 remaining on piano
        self.assertEqual(len(piano), 3)
        for n in piano:
            self.assertNotIn("vocal", n)  # vocal metadata stripped on non-vocal track
        self.assertEqual(piano[-1]["tick"], 7440)
        self.assertEqual(piano[-1]["duration"], 240)  # clamped cleanly at 7680

        vocal = result["vocalNotes"]
        # Originally 3 -> cut 1 -> moved 2 from piano -> 4 vocal notes remaining
        self.assertEqual(len(vocal), 4)
        self.assertEqual([n["tick"] for n in vocal], [480, 960, 1920, 2400])

    def test_ui_and_audio_integration_markers(self):
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        pianoroll_js = (WEB_DIR / "pianoroll.js").read_text(encoding="utf-8")
        audio_js = (WEB_DIR / "audio.js").read_text(encoding="utf-8")

        self.assertNotIn('id="timeline-point"', html)
        self.assertNotIn('id="timeline-range"', html)
        for marker in (
            'id="loop-range-toggle"',
            'id="paste-notes-btn"',
            'id="select-range-notes"',
            'id="editor-tips-panel"',
            'id="editor-context-tip"',
            'class="marquee-selection"',
            'data-range-edge="left"',
            'data-range-edge="right"',
        ):
            self.assertIn(marker, html)

        self.assertNotIn('timelineMode === "range"', pianoroll_js)
        self.assertIn("attachRollCanvasInteractions", pianoroll_js)
        self.assertIn("loopRangeEnabled", audio_js)
        self.assertIn("playbackEndTick", audio_js)


if __name__ == "__main__":
    unittest.main()
