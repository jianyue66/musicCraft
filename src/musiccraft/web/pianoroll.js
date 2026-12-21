function ticksPerBar(meter, ppq) {
  return meter[0] * ppq * 4 / meter[1];
}

function revealTrack() {
  const notes = current.score.tracks.find((track) => track.role === current.trackRole)?.notes;
  if (!notes?.length) return;
  const highest = Math.max(...notes.map((note) => note.pitch));
  const key = byId("piano-labels").querySelector(`[data-pitch="${highest}"]`);
  if (key) byId("piano-roll-wrap").scrollTop = Math.max(0, key.offsetTop - key.offsetHeight);
}

function revealSplitTrack() {
  const splitTrack = typeof getSplitTrack === "function" ? getSplitTrack() : null;
  const wrap = byId("split-piano-wrap");
  if (!splitTrack?.notes?.length || !wrap) return;
  const highest = Math.max(...splitTrack.notes.map((note) => note.pitch));
  const key = byId("split-piano-labels")?.querySelector(`[data-pitch="${highest}"]`);
  if (key) wrap.scrollTop = Math.max(0, key.offsetTop - key.offsetHeight);
}

function renderPianoFor(plan) {
  const layout = byId("piano-roll-wrap");
  layout.style.setProperty("--pitch-row", `${basePitchRow * zoom}px`);
  const labels = byId("piano-labels"); labels.replaceChildren();
  // Include the full MIDI range so manually edited pitches remain visible.
  for (let pitch = 127; pitch >= 0; pitch--) {
    const key = document.createElement("button");
    key.type = "button";
    key.className = "piano-key";
    key.classList.toggle("black", [1, 3, 6, 8, 10].includes(pitch % 12));
    key.dataset.pitch = pitch;
    key.textContent = pitch % 12 === 0 ? `C${Math.floor(pitch / 12) - 1}` : "";
    key.title = `试听音符 ${pitch}`;
    key.onclick = () => previewPitch(pitch);
    labels.append(key);
  }
  const barTicks = ticksPerBar(plan.meter, current.score.ppq);
  const width = current.score.length_ticks / current.score.ppq * pixelsPerQuarter;
  byId("piano-roll").style.width = `${width + 1}px`;
  byId("piano-roll").style.height = "calc(128 * var(--pitch-row))";
  const rulerEl = byId("bar-ruler");
  rulerEl.style.width = `${width + 1}px`;
  rulerEl.setAttribute("aria-valuemax", current.score.length_ticks);
  const marks = byId("bar-marks");
  marks.replaceChildren();
  for (let tick = 0, bar = 1; tick < current.score.length_ticks; tick += barTicks, bar++) {
    const mark = document.createElement("span");
    mark.style.left = `${tick / current.score.ppq * pixelsPerQuarter}px`;
    mark.textContent = bar;
    marks.append(mark);
  }
  renderGrid(barTicks, plan.meter[1] === 8 ? current.score.ppq * 1.5 : current.score.ppq);
  renderSplitPianoFor(plan);
  setPlayhead(playheadTick);
  renderTimelineSelection();
}

let selectedNoteIds = new Set();
let selectionTrackRole = null;
let activeRollTrackRole = null;
let marqueeDrag = null;
let rangeDrag = null;
let suppressNextRollClick = false;

function setActiveRollTrackRole(role) {
  activeRollTrackRole = role || null;
  if (typeof updateEditorTips === "function") updateEditorTips();
}

function getSelectionTrack() {
  if (!current || !selectionTrackRole) return null;
  return current.score.tracks.find((track) => track.role === selectionTrackRole) ?? null;
}

function getSelectedNotesList(track = getSelectionTrack()) {
  if (!track || !selectedNoteIds.size || selectionTrackRole !== track.role) return [];
  return track.notes.filter((note) => selectedNoteIds.has(note.id));
}

function getActiveRollContext() {
  const splitTrack = typeof getSplitTrack === "function" ? getSplitTrack() : null;
  if (splitTrack && activeRollTrackRole === splitTrack.role) {
    return { track: splitTrack, rollId: "split-piano-roll", layerId: "split-notes-layer" };
  }
  const selectedTrack = getSelectedTrack();
  if (selectedTrack) activeRollTrackRole = selectedTrack.role;
  return { track: selectedTrack, rollId: "piano-roll", layerId: "notes-layer" };
}

function syncNoteSelectionClasses() {
  for (const el of document.querySelectorAll("#notes-layer .note, #split-notes-layer .note")) {
    const isSel = selectionTrackRole === el.dataset.trackRole && selectedNoteIds.has(el.dataset.id);
    el.classList.toggle("selected", isSel);
  }
}

function makeUniqueNoteId(track) {
  const ids = new Set(track.notes.map((n) => n.id));
  let idx = track.notes.length + 1;
  while (ids.has(`${track.role}-${idx}`)) idx++;
  return `${track.role}-${idx}`;
}

function handlePianoRollZoom(wrap, labelsId, rulerHeightPx, event) {
  if (!event.ctrlKey || !current || !event.deltaY) return;
  event.preventDefault();
  const nextZoom = Math.max(.5, Math.min(3, zoom * (event.deltaY < 0 ? 1.1 : 1 / 1.1)));
  if (nextZoom === zoom) return;
  const rect = wrap.getBoundingClientRect();
  const keyboardWidth = byId(labelsId).offsetWidth;
  const x = Math.max(0, event.clientX - rect.left - wrap.clientLeft - keyboardWidth);
  const y = Math.max(0, event.clientY - rect.top - wrap.clientTop - rulerHeightPx);
  const anchorX = wrap.scrollLeft + x;
  const anchorY = wrap.scrollTop + y;
  const ratio = nextZoom / zoom;
  zoom = nextZoom;
  pixelsPerQuarter = basePixelsPerQuarter * zoom;
  renderPianoFor(current.plan);
  renderNotes();
  const nextLeft = Math.max(0, anchorX * ratio - x);
  wrap.scrollLeft = nextLeft;
  const other = wrap.id === "piano-roll-wrap" ? byId("split-piano-wrap") : byId("piano-roll-wrap");
  if (other) other.scrollLeft = nextLeft;
  wrap.scrollTop = Math.max(0, anchorY * ratio - y);
}

byId("piano-roll-wrap").addEventListener("wheel", (event) => {
  handlePianoRollZoom(byId("piano-roll-wrap"), "piano-labels", byId("bar-ruler").offsetHeight, event);
}, { passive: false });

byId("split-piano-wrap")?.addEventListener("wheel", (event) => {
  handlePianoRollZoom(byId("split-piano-wrap"), "split-piano-labels", 0, event);
}, { passive: false });

let syncingSplitScroll = false;
byId("piano-roll-wrap").addEventListener("scroll", () => {
  if (syncingSplitScroll) return;
  const splitWrap = byId("split-piano-wrap");
  if (!splitWrap || byId("split-piano-pane")?.hidden) return;
  syncingSplitScroll = true;
  splitWrap.scrollLeft = byId("piano-roll-wrap").scrollLeft;
  syncingSplitScroll = false;
});
byId("split-piano-wrap")?.addEventListener("scroll", () => {
  if (syncingSplitScroll) return;
  syncingSplitScroll = true;
  byId("piano-roll-wrap").scrollLeft = byId("split-piano-wrap").scrollLeft;
  syncingSplitScroll = false;
});

function renderGridInto(grid, barTicks, beatTicks) {
  grid.replaceChildren();
  const eighthTicks = current.score.ppq / 2;
  for (let tick = 0; tick <= current.score.length_ticks; tick += eighthTicks) {
    const line = document.createElement("span");
    line.className = "grid-line";
    if (tick % barTicks === 0) line.classList.add("bar");
    else if (tick % beatTicks === 0) line.classList.add("beat");
    line.style.left = `${tick / current.score.ppq * pixelsPerQuarter}px`;
    grid.append(line);
  }
}

function renderGrid(barTicks, beatTicks) {
  renderGridInto(byId("grid-lines"), barTicks, beatTicks);
}

function renderSplitPianoFor(plan) {
  const stack = byId("piano-roll-stack");
  const divider = byId("split-piano-divider");
  const pane = byId("split-piano-pane");
  const wrap = byId("split-piano-wrap");
  const splitTrack = typeof getSplitTrack === "function" ? getSplitTrack() : null;
  const active = !!current && !!plan && !!splitTrack;
  if (stack) stack.classList.toggle("is-split", active);
  if (divider) divider.hidden = !active;
  if (pane) pane.hidden = !active;
  if (!active || !wrap) return;

  const inst = instrumentByTrack(splitTrack);
  const swatch = byId("split-track-swatch");
  if (swatch) swatch.style.background = getInstrumentColor(inst);
  const select = byId("split-track-select");
  if (select) {
    select.replaceChildren(...current.score.tracks.map((t) => new Option(`${t.name}（${t.notes.length} 音符）`, t.role)));
    select.value = splitTrack.role;
  }

  wrap.style.setProperty("--pitch-row", `${basePitchRow * zoom}px`);
  wrap.classList.toggle("has-score", !!current);
  const labels = byId("split-piano-labels");
  labels.replaceChildren();
  for (let pitch = 127; pitch >= 0; pitch--) {
    const key = document.createElement("button");
    key.type = "button";
    key.className = "piano-key";
    key.classList.toggle("black", [1, 3, 6, 8, 10].includes(pitch % 12));
    key.dataset.pitch = pitch;
    key.textContent = pitch % 12 === 0 ? `C${Math.floor(pitch / 12) - 1}` : "";
    key.title = `试听 ${splitTrack.name} 音符 ${pitch}`;
    key.onclick = () => previewPitch(pitch, splitTrack);
    labels.append(key);
  }
  const barTicks = ticksPerBar(plan.meter, current.score.ppq);
  const width = current.score.length_ticks / current.score.ppq * pixelsPerQuarter;
  const roll = byId("split-piano-roll");
  roll.style.width = `${width + 1}px`;
  roll.style.height = "calc(128 * var(--pitch-row))";
  renderGridInto(byId("split-grid-lines"), barTicks, plan.meter[1] === 8 ? current.score.ppq * 1.5 : current.score.ppq);
  wrap.scrollLeft = byId("piano-roll-wrap").scrollLeft;
}

async function previewPitch(pitch, targetTrack = getSelectedTrack()) {
  const Audio = window.AudioContext || window.webkitAudioContext;
  if (!Audio) return;
  const context = new Audio();
  const track = targetTrack ?? getSelectedTrack();
  const instrument = instrumentByTrack(track);
  if (instrument === "vocal") {
    try {
      await context.resume();
      const source = scheduleSynthVocal(context, context.destination, track, { pitch, velocity: 95 }, context.currentTime + .03, 0, .45);
      if (!source) {
        context.close().catch(() => {});
        return;
      }
      source.addEventListener("ended", () => context.close().catch(() => {}), { once: true });
    } catch (error) {
      byId("playback-status").textContent = error.message;
      context.close().catch(() => {});
    }
    return;
  }
  const noise = instrument === "drums" ? drumNoise(context) : null;
  const source = scheduleNote(context, context.destination, instrument, { pitch, velocity: 95 }, context.currentTime + .01, .52, noise);
  source.addEventListener("ended", () => context.close().catch(() => {}), { once: true });
}

function addNoteOnRollDoubleClick(event, track, rollId, layerId) {
  if (!track || event.target.closest(".note, .range-edge, #vocal-phrase-strip")) return;
  if (track.notes.length >= 4096) {
    byId("status").textContent = "每轨最多支持 4096 个音符。";
    return;
  }
  const { ppq, length_ticks: length } = current.score;
  const step = ppq / 2;
  const rect = byId(rollId).getBoundingClientRect();
  const rowHeight = basePitchRow * zoom;
  const rawTick = (event.clientX - rect.left) / pixelsPerQuarter * ppq;
  if (rawTick < 0 || rawTick >= length) return;
  const tick = Math.min(Math.round(rawTick / step), Math.ceil(length / step) - 1) * step;
  const pitch = Math.max(0, Math.min(127, 127 - Math.floor((event.clientY - rect.top) / rowHeight)));
  const note = { id: makeUniqueNoteId(track), pitch, tick, duration: Math.min(step, length - tick), velocity: 80 };
  track.notes.push(note);
  if (isVocalTrack(track)) enforceMonophonyOnTrack(track, new Set([note.id]));
  activeRollTrackRole = track.role;
  selectionTrackRole = track.role;
  selectedNoteIds = new Set([note.id]);
  markScoreDirty("添加音符");
  renderScore();
  inspectSelection();
}

byId("piano-roll").ondblclick = (event) => addNoteOnRollDoubleClick(event, getSelectedTrack(), "piano-roll", "notes-layer");
byId("split-piano-roll")?.addEventListener("dblclick", (event) => {
  const splitTrack = typeof getSplitTrack === "function" ? getSplitTrack() : null;
  addNoteOnRollDoubleClick(event, splitTrack, "split-piano-roll", "split-notes-layer");
});

function renderTrackNotesInto(track, layer, rollId) {
  layer.replaceChildren();
  if (!track) return;
  const instColor = getInstrumentColor(instrumentByTrack(track));
  const vocal = isVocalTrack(track);
  for (const note of track.notes) {
    const element = document.createElement("div");
    element.className = vocal ? "note vocal-note" : "note";
    if (!vocal && rollId === "split-piano-roll") {
      element.style.background = instColor;
      element.style.borderColor = "rgba(255,255,255,0.45)";
    }
    if (selectionTrackRole === track.role && selectedNoteIds.has(note.id)) {
      element.classList.add("selected");
    }
    element.dataset.id = note.id;
    element.dataset.trackRole = track.role;
    element.style.left = `${note.tick / current.score.ppq * pixelsPerQuarter}px`;
    positionPitch(element, note.pitch);
    element.style.width = `${Math.max(8, note.duration / current.score.ppq * pixelsPerQuarter)}px`;
    element.title = `${track.name} · ${note.id} · 音高 ${note.pitch}`;
    if (vocal) renderVocalNoteLabel(element, note, track);
    element.onclick = (event) => {
      event.stopPropagation();
    };
    attachNoteDrag(element, track, note, rollId);
    attachResizeHandle(element, track, note, "left", rollId);
    attachResizeHandle(element, track, note, "right", rollId);
    layer.append(element);
  }
}

function renderNotes() {
  renderTrackNotesInto(getSelectedTrack(), byId("notes-layer"), "piano-roll");
  const splitLayer = byId("split-notes-layer");
  if (splitLayer) {
    const splitTrack = typeof getSplitTrack === "function" ? getSplitTrack() : null;
    renderTrackNotesInto(splitTrack, splitLayer, "split-piano-roll");
  }
  if (typeof renderVocalPhraseStrip === "function") renderVocalPhraseStrip();
  inspectSelection();
}

function positionPitch(element, pitch) {
  element.style.top = `calc(${127 - pitch} * var(--pitch-row) + 3px)`;
  element.classList.toggle("vocal-note-at-top", pitch === 127);
}

function resetNoteSelection() {
  selectedNoteIds.clear();
  selectionTrackRole = null;
  syncNoteSelectionClasses();
  clearVocalProperties();
  const inspector = byId("note-inspector");
  if (inspector) inspector.innerHTML = "<strong>未选中音符</strong>";
  const noteProperties = byId("note-properties");
  if (noteProperties) noteProperties.hidden = true;
  for (const input of document.querySelectorAll("[data-note-field]")) {
    input.disabled = true;
    input.value = "";
    input.onchange = null;
  }
  if (typeof updateEditorTips === "function") updateEditorTips();
}

function setNoteProperties(track, note) {
  const vocal = isVocalTrack(track);
  const noteProperties = byId("note-properties");
  noteProperties.hidden = false;
  noteProperties.classList.toggle("vocal-note-properties", vocal);
  showVocalProperties(track, note);
  document.querySelectorAll("[data-note-field]").forEach((input) => {
    input.disabled = false;
    input.value = note[input.dataset.noteField];
    input.onchange = () => {
      const field = input.dataset.noteField;
      const value = Number(input.value);
      if (!Number.isFinite(value)) return;
      note[field] = field === "tick" ? Math.max(0, Math.min(current.score.length_ticks - note.duration, Math.round(value))) : Math.round(value);
      if (field === "pitch") note.pitch = Math.max(0, Math.min(127, note.pitch));
      if (field === "duration") note.duration = Math.max(1, Math.min(current.score.length_ticks - note.tick, note.duration));
      if (field === "velocity") note.velocity = Math.max(1, Math.min(127, note.velocity));
      markScoreDirty("修改音符属性");
      renderScore();
      setNoteProperties(track, note);
    };
  });
}

function syncNoteProperties(note) {
  document.querySelectorAll("[data-note-field]").forEach((input) => { input.value = note[input.dataset.noteField]; });
}

function attachNoteDrag(element, track, note, rollId = "piano-roll") {
  element.onpointerdown = (event) => startNoteGesture(event, element, track, note, undefined, rollId);
}

function attachResizeHandle(element, track, note, side, rollId = "piano-roll") {
  const handle = document.createElement("span");
  handle.className = `note-resize ${side}`;
  handle.title = side === "left" ? "调整开始位置" : "调整结束位置";
  handle.onpointerdown = (event) => {
    event.stopPropagation();
    startNoteGesture(event, element, track, note, side, rollId);
  };
  element.append(handle);
}

function applyBatchNoteMove(snapshots, rawDeltaTick, rawDeltaPitch, ppq, lengthTicks, freeSnap = false) {
  if (!snapshots.length) return { moved: false, deltaTick: 0, deltaPitch: 0 };
  const step = ppq / 2;
  const minTick = Math.min(...snapshots.map((s) => s.tick));
  const maxEnd = Math.max(...snapshots.map((s) => s.tick + s.duration));
  const minPitch = Math.min(...snapshots.map((s) => s.pitch));
  const maxPitch = Math.max(...snapshots.map((s) => s.pitch));
  const qTick = freeSnap ? Math.round(rawDeltaTick) : Math.round(rawDeltaTick / step) * step;
  const deltaTick = Math.max(-minTick, Math.min(lengthTicks - maxEnd, qTick));
  const deltaPitch = Math.max(-minPitch, Math.min(127 - maxPitch, Math.round(rawDeltaPitch)));
  let moved = false;
  for (const snap of snapshots) {
    const nextTick = snap.tick + deltaTick;
    const nextPitch = snap.pitch + deltaPitch;
    if (nextTick !== snap.note.tick || nextPitch !== snap.note.pitch) moved = true;
    snap.note.tick = nextTick;
    snap.note.pitch = nextPitch;
  }
  return { moved: snapshots.some((s) => s.note.tick !== s.tick || s.note.pitch !== s.pitch), deltaTick, deltaPitch, anyTickChange: moved };
}

function applyBatchNoteResize(snapshots, side, rawDeltaTick, ppq, lengthTicks, freeSnap = false) {
  if (!snapshots.length) return false;
  const step = ppq / 2;
  const qDelta = freeSnap ? Math.round(rawDeltaTick) : Math.round(rawDeltaTick / step) * step;
  for (const snap of snapshots) {
    const end = snap.tick + snap.duration;
    if (side === "left") {
      const nextTick = Math.max(0, Math.min(end - 1, snap.tick + qDelta));
      snap.note.tick = nextTick;
      snap.note.duration = end - nextTick;
    } else {
      const nextEnd = Math.max(snap.tick + 1, Math.min(lengthTicks, end + qDelta));
      snap.note.duration = nextEnd - snap.tick;
    }
  }
  return snapshots.some((s) => s.note.tick !== s.tick || s.note.duration !== s.duration);
}

function enforceMonophonyOnTrack(track, preferredIds = new Set()) {
  if (!track || !isVocalTrack(track) || track.notes.length < 2) return;
  const sorted = [...track.notes].sort((a, b) => (
    (a.tick - b.tick)
    || ((preferredIds.has(a.id) ? 1 : 0) - (preferredIds.has(b.id) ? 1 : 0))
  ));
  const kept = [];
  for (const note of sorted) {
    if (kept.length) {
      const prev = kept[kept.length - 1];
      if (prev.tick === note.tick) {
        kept.pop();
      } else if (prev.tick + prev.duration > note.tick) {
        prev.duration = Math.max(1, note.tick - prev.tick);
      }
    }
    kept.push(note);
  }
  track.notes = kept;
}

function startNoteGesture(event, element, track, note, side, rollId = "piano-roll") {
  if (event.button !== 0 || !event.isPrimary) return;
  event.preventDefault();
  event.stopPropagation();
  activeRollTrackRole = track.role;

  const hasModifier = event.shiftKey || event.ctrlKey || event.metaKey;
  if (!side && hasModifier) {
    if (selectionTrackRole !== track.role) {
      selectionTrackRole = track.role;
      selectedNoteIds = new Set();
    }
    if (selectedNoteIds.has(note.id)) {
      selectedNoteIds.delete(note.id);
      if (!selectedNoteIds.size) selectionTrackRole = null;
    } else {
      selectedNoteIds.add(note.id);
    }
    syncNoteSelectionClasses();
    inspectSelection();
    return;
  }

  const wasAlreadyInMulti = selectionTrackRole === track.role && selectedNoteIds.has(note.id) && selectedNoteIds.size > 1;
  if (selectionTrackRole !== track.role || !selectedNoteIds.has(note.id)) {
    selectionTrackRole = track.role;
    selectedNoteIds = new Set([note.id]);
    syncNoteSelectionClasses();
    inspectSelection();
  } else {
    updateEditorTips();
  }

  element.setPointerCapture(event.pointerId);

  const layer = byId(rollId === "split-piano-roll" ? "split-notes-layer" : "notes-layer");
  const domById = new Map();
  if (layer) {
    for (const child of layer.children) {
      if (child.dataset?.id) domById.set(child.dataset.id, child);
    }
  }
  const targetNotes = getSelectedNotesList(track);
  if (!targetNotes.some((n) => n === note)) targetNotes.push(note);

  const snapshots = targetNotes.map((n) => ({
    note: n,
    id: n.id,
    tick: n.tick,
    pitch: n.pitch,
    duration: n.duration,
    el: domById.get(n.id) ?? (n === note ? element : null),
  }));

  const { ppq, length_ticks: length } = current.score;
  const rowHeight = basePitchRow * zoom;
  const roll = byId(rollId) ?? byId("piano-roll");
  const origin = roll.getBoundingClientRect();
  const startX = event.clientX - origin.left;
  const startY = event.clientY - origin.top;
  const cloneOnDrag = !side && event.altKey;
  let cloned = false;
  let movedEnough = false;
  let changed = false;

  const ensureCloned = () => {
    if (cloned || !cloneOnDrag) return;
    cloned = true;
    const nextIds = new Set();
    for (const snap of snapshots) {
      const origNote = snap.note;
      if (layer && snap.el) {
        const ghost = snap.el.cloneNode(true);
        ghost.classList.remove("selected");
        ghost.style.left = `${snap.tick / ppq * pixelsPerQuarter}px`;
        ghost.style.width = `${Math.max(8, snap.duration / ppq * pixelsPerQuarter)}px`;
        positionPitch(ghost, snap.pitch);
        layer.append(ghost);
      }
      const clonedId = makeUniqueNoteId(track);
      const clonedNote = {
        id: clonedId,
        pitch: origNote.pitch,
        tick: origNote.tick,
        duration: origNote.duration,
        velocity: origNote.velocity,
      };
      if (isVocalTrack(track) && origNote.vocal) clonedNote.vocal = structuredClone(origNote.vocal);
      track.notes.push(clonedNote);
      snap.note = clonedNote;
      snap.id = clonedId;
      if (snap.el) snap.el.dataset.id = clonedId;
      nextIds.add(clonedId);
    }
    selectedNoteIds = nextIds;
    selectionTrackRole = track.role;
  };

  const move = (pointer) => {
    if (pointer.pointerId !== event.pointerId) return;
    const rect = roll.getBoundingClientRect();
    const dx = pointer.clientX - rect.left - startX;
    const dy = pointer.clientY - rect.top - startY;
    if (Math.hypot(dx, dy) >= 3) movedEnough = true;
    const rawDeltaTick = dx / pixelsPerQuarter * ppq;
    const rawDeltaPitch = -Math.round(dy / rowHeight);

    if (side) {
      changed = applyBatchNoteResize(snapshots, side, rawDeltaTick, ppq, length, pointer.altKey);
    } else {
      if (cloneOnDrag && !cloned) {
        const step = ppq / 2;
        const previewTick = Math.round(rawDeltaTick / step) * step;
        if (previewTick !== 0 || rawDeltaPitch !== 0) ensureCloned();
      }
      if (!cloneOnDrag || cloned) {
        const res = applyBatchNoteMove(snapshots, rawDeltaTick, rawDeltaPitch, ppq, length, !cloneOnDrag && pointer.altKey);
        changed = cloned || res.moved;
      }
    }

    for (const snap of snapshots) {
      if (!snap.el) continue;
      snap.el.style.left = `${snap.note.tick / ppq * pixelsPerQuarter}px`;
      snap.el.style.width = `${Math.max(8, snap.note.duration / ppq * pixelsPerQuarter)}px`;
      positionPitch(snap.el, snap.note.pitch);
    }
    if (snapshots.length === 1) syncNoteProperties(snapshots[0].note);
    if (typeof previewScoreDirty === "function") previewScoreDirty(changed);
  };

  const finish = () => {
    element.removeEventListener("pointermove", move);
    if (changed) {
      if (isVocalTrack(track)) {
        enforceMonophonyOnTrack(track, new Set(snapshots.map((s) => s.id)));
        selectedNoteIds = new Set([...selectedNoteIds].filter((id) => track.notes.some((n) => n.id === id)));
      }
      const n = snapshots.length;
      const actionLabel = cloned
        ? (n > 1 ? `克隆 ${n} 个音符` : "克隆音符")
        : side
          ? (n > 1 ? `批量调整 ${n} 个音符时值` : "调整音符时值")
          : (n > 1 ? `批量移动 ${n} 个音符` : "移动音符");
      markScoreDirty(actionLabel);
      renderScore();
      inspectSelection();
    } else if (!movedEnough && wasAlreadyInMulti && !cloneOnDrag) {
      selectionTrackRole = track.role;
      selectedNoteIds = new Set([note.id]);
      syncNoteSelectionClasses();
      inspectSelection();
    }
  };
  element.addEventListener("pointermove", move);
  element.addEventListener("lostpointercapture", finish, { once: true });
}

function inspectSelection() {
  const track = getSelectionTrack();
  const notes = getSelectedNotesList(track);
  if (!track || !notes.length) {
    if (selectedNoteIds.size || selectionTrackRole) {
      selectedNoteIds.clear();
      selectionTrackRole = null;
      syncNoteSelectionClasses();
    }
    clearVocalProperties();
    const inspector = byId("note-inspector");
    if (inspector) inspector.innerHTML = "<strong>未选中音符</strong>";
    const noteProperties = byId("note-properties");
    if (noteProperties) noteProperties.hidden = true;
    for (const input of document.querySelectorAll("[data-note-field]")) {
      input.disabled = true;
      input.value = "";
      input.onchange = null;
    }
    if (typeof updateEditorTips === "function") updateEditorTips();
    return;
  }
  if (notes.length === 1) {
    const note = notes[0];
    const inspector = byId("note-inspector");
    inspector.replaceChildren();
    const label = document.createElement("strong");
    label.textContent = `${track.name} · ${note.id}`;
    setNoteProperties(track, note);
    const dupBtn = document.createElement("button");
    dupBtn.type = "button";
    dupBtn.className = "secondary";
    dupBtn.textContent = "顺延复制";
    dupBtn.title = "Ctrl+D";
    dupBtn.onclick = () => duplicateSelectionOrRange();
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "secondary";
    remove.textContent = "删除";
    remove.onclick = () => deleteSelectedNotes();
    inspector.append(label, dupBtn, remove);
    appendCrossTrackTransferSelect(inspector, track);
    if (typeof updateEditorTips === "function") updateEditorTips();
    return;
  }

  clearVocalProperties();
  const noteProperties = byId("note-properties");
  if (noteProperties) noteProperties.hidden = true;
  for (const input of document.querySelectorAll("[data-note-field]")) {
    input.disabled = true;
    input.value = "";
    input.onchange = null;
  }
  const inspector = byId("note-inspector");
  inspector.replaceChildren();
  const label = document.createElement("strong");
  label.textContent = `已选中 ${notes.length} 个音符 · ${track.name}`;
  const actions = document.createElement("div");
  actions.className = "inspector-batch-actions";
  const addBtn = (text, title, onClick) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "secondary";
    btn.textContent = text;
    if (title) btn.title = title;
    btn.onclick = onClick;
    actions.append(btn);
  };
  addBtn("-8度", "Shift+↓", () => transposeSelectedNotes(-12));
  addBtn("-半音", "↓", () => transposeSelectedNotes(-1));
  addBtn("+半音", "↑", () => transposeSelectedNotes(1));
  addBtn("+8度", "Shift+↑", () => transposeSelectedNotes(12));
  addBtn("复制", "Ctrl+C", () => copySelectionOrRange());
  addBtn("剪切", "Ctrl+X", () => cutSelectionOrRange());
  addBtn("顺延", "Ctrl+D", () => duplicateSelectionOrRange());
  addBtn("删除", "Delete", () => deleteSelectedNotes());
  inspector.append(label, actions);
  appendCrossTrackTransferSelect(inspector, track);
  if (typeof updateEditorTips === "function") updateEditorTips();
}

function appendCrossTrackTransferSelect(container, sourceTrack) {
  const otherTracks = (current?.score?.tracks ?? []).filter((t) => t !== sourceTrack);
  if (!otherTracks.length) return;
  const select = document.createElement("select");
  select.className = "note-copy-select";
  select.ariaLabel = "跨轨复制或移动选中片段";
  select.add(new Option("跨轨到…", ""));
  for (const target of otherTracks) {
    select.add(new Option(`复制到 → ${target.name}`, `copy:${target.role}`));
    select.add(new Option(`移动到 → ${target.name}`, `move:${target.role}`));
  }
  select.onchange = () => {
    const raw = select.value;
    select.value = "";
    if (!raw) return;
    const sep = raw.indexOf(":");
    const mode = raw.slice(0, sep);
    const targetRole = raw.slice(sep + 1);
    crossTrackTransferSelected(targetRole, mode);
  };
  container.append(select);
}

function inspectNote(track, note, element) {
  activeRollTrackRole = track.role;
  selectionTrackRole = track.role;
  selectedNoteIds = new Set([note.id]);
  syncNoteSelectionClasses();
  if (element) element.classList.add("selected");
  inspectSelection();
}

const ruler = byId("bar-ruler");

function updateEditorTips() {
  const tipEl = byId("editor-context-tip");
  const loopBtn = byId("loop-range-toggle");
  const pasteBtn = byId("paste-notes-btn");
  const hasRange = !!current && !!selectedRange && selectedRange[1] > selectedRange[0];
  if (loopBtn) {
    loopBtn.disabled = !hasRange;
    loopBtn.setAttribute("aria-pressed", String(!!loopRangeEnabled));
  }
  if (pasteBtn) {
    pasteBtn.hidden = !current || !(typeof noteClipboard !== "undefined" && noteClipboard?.notes?.length);
  }
  if (!tipEl) return;
  if (!current) {
    tipEl.textContent = "选择或新建一个项目后，点击时间轴定位取点，在卷帘空白处拖动框选段。";
    return;
  }
  if (marqueeDrag?.active) {
    tipEl.textContent = "正在拖动框选时间段与音符（按住 Alt 可取消网格吸附）。";
    return;
  }
  if (typeof noteClipboard !== "undefined" && noteClipboard?.notes?.length) {
    const focusName = getActiveRollContext().track?.name ?? "当前轨";
    tipEl.textContent = `剪贴板已有 ${noteClipboard.notes.length} 个音符（来自「${noteClipboard.sourceName}」）：点击时间轴取点后按 Ctrl+V 粘贴到「${focusName}」。`;
    return;
  }
  if (selectedNoteIds.size > 1) {
    tipEl.textContent = `已选中 ${selectedNoteIds.size} 个音符：拖动整体移位 · Alt+拖克隆 · Ctrl+C/X/D 复制/剪切/顺延 · ↑↓ 升降音 · Del 删除。`;
    return;
  }
  if (selectedNoteIds.size === 1) {
    tipEl.textContent = "单音编辑：拖动移位/调时值 · Shift/Ctrl+点击可加选 · Ctrl+C/D 复制顺延 · Del 删除。";
    return;
  }
  if (hasRange) {
    tipEl.textContent = "已选段：可调用 AI 重绘、点「全选段内」批选音符，或开启「循环选段」往复试听；拖动选区边线可微调范围。";
    return;
  }
  tipEl.textContent = "点击时间轴定位起点（取点）；空白处滑动默认段选；双击添音；Ctrl+滚轮缩放。";
}

function resetTimeline() {
  const wrap = byId("piano-roll-wrap");
  wrap.classList.toggle("has-score", !!current);
  wrap.scrollLeft = 0;
  ruler.tabIndex = current ? 0 : -1;
  ruler.setAttribute("aria-disabled", String(!current));
  ruler.setAttribute("aria-valuemax", current?.score.length_ticks ?? 0);
  byId("play").disabled = !hasPlayableNotes();
  setPlayhead(0);
  clearTimelineRange();
}

function renderTimelineSelection() {
  const wrap = byId("piano-roll-wrap");
  const highlight = selectedRange && selectedRange[1] > selectedRange[0] ? selectedRange : undefined;
  for (const w of [wrap, byId("split-piano-wrap")]) {
    if (!w) continue;
    w.classList.toggle("has-timeline-selection", !!highlight && !!current);
    if (highlight && current) {
      const scale = pixelsPerQuarter / current.score.ppq;
      w.style.setProperty("--range-left", `${highlight[0] * scale}px`);
      w.style.setProperty("--range-width", `${Math.max(1, (highlight[1] - highlight[0]) * scale)}px`);
    }
  }
  ruler.title = "点击或拖动时间轴定位试听起点（取点）；在下方空白区域滑动可段选";
  ruler.setAttribute("aria-label", "播放位置（取点）");
  ruler.setAttribute("aria-valuenow", Math.round(playheadTick));
  byId("range-context").hidden = !highlight;
  let rangeBarHint = "";
  if (highlight && current) {
    const barTicks = ticksPerBar(current.plan.meter, current.score.ppq);
    const firstBar = Math.floor(highlight[0] / barTicks) + 1;
    const lastBar = Math.floor((highlight[1] - 1) / barTicks) + 1;
    rangeBarHint = firstBar === lastBar ? `第 ${firstBar} 小节 · ` : `第 ${firstBar}–${lastBar} 小节 · `;
    if (!localMidiHealth && typeof refreshLocalMidiHealth === "function") refreshLocalMidiHealth();
  }
  byId("range-context-text").textContent = highlight ? `选段：${rangeBarHint}tick ${highlight[0]}–${highlight[1]}` : "";
  updateInfillPanel();
  updateEditorTips();
}

function clearTimelineRange() {
  const pointerId = timelineDrag?.pointerId;
  timelineDrag = null;
  if (pointerId !== undefined && ruler.hasPointerCapture(pointerId)) ruler.releasePointerCapture(pointerId);
  rangeDrag = null;
  selectedRange = undefined;
  infillSelectionKey = "";
  infillTrackSelection.clear();
  renderTimelineSelection();
}

byId("clear-range").onclick = () => {
  clearTimelineRange();
  byId("prompt").focus();
};

byId("select-range-notes")?.addEventListener("click", () => {
  selectNotesInTimelineRange();
});

byId("loop-range-toggle")?.addEventListener("click", () => {
  if (!current || !selectedRange) return;
  loopRangeEnabled = !loopRangeEnabled;
  updateEditorTips();
  if (typeof setPlaybackStatus === "function") {
    setPlaybackStatus(loopRangeEnabled ? "已开启选段循环试听" : "已关闭选段循环");
  }
});

byId("paste-notes-btn")?.addEventListener("click", () => {
  pasteClipboardAtPlayhead();
});

function setPlayhead(tick) {
  playheadTick = Math.max(0, Math.min(tick, current?.score.length_ticks ?? 0));
  const x = playheadTick / (current?.score.ppq ?? 1) * pixelsPerQuarter;
  byId("piano-roll-wrap").style.setProperty("--playhead-x", `${x}px`);
  byId("split-piano-wrap")?.style.setProperty("--playhead-x", `${x}px`);
  ruler.setAttribute("aria-valuenow", Math.round(playheadTick));
}

function revealPlayhead(tick = playheadTick) {
  const wrap = byId("piano-roll-wrap");
  const keyboard = byId("piano-labels").offsetWidth;
  const x = tick / current.score.ppq * pixelsPerQuarter;
  const visibleWidth = wrap.clientWidth - keyboard;
  if (visibleWidth <= 0) return;
  if (x < wrap.scrollLeft) wrap.scrollLeft = x;
  else if (x >= wrap.scrollLeft + visibleWidth - 1) wrap.scrollLeft = x;
  const splitWrap = byId("split-piano-wrap");
  if (splitWrap && !byId("split-piano-pane")?.hidden) splitWrap.scrollLeft = wrap.scrollLeft;
}

function seekFromPointer(event) {
  const x = event.clientX - byId("bar-ruler").getBoundingClientRect().left;
  setPlayhead(Math.round(x / pixelsPerQuarter * current.score.ppq));
}

ruler.onpointerdown = (event) => {
  if (!current || !event.isPrimary || event.button !== 0) return;
  ruler.focus({ preventScroll: true });
  ruler.setPointerCapture(event.pointerId);
  timelineDrag = { pointerId: event.pointerId, resume: !!playback };
  stopPlayback();
  seekFromPointer(event);
};
ruler.onpointermove = (event) => {
  if (timelineDrag?.pointerId !== event.pointerId) return;
  seekFromPointer(event);
};
ruler.onpointerup = (event) => {
  if (timelineDrag?.pointerId !== event.pointerId) return;
  seekFromPointer(event);
  const { resume } = timelineDrag;
  timelineDrag = null;
  if (resume) startPlayback();
};
ruler.onlostpointercapture = (event) => {
  if (timelineDrag?.pointerId !== event.pointerId) return;
  timelineDrag = null;
};
ruler.onkeydown = (event) => {
  if (!current || timelineDrag) return;
  if (event.key === "Escape" && selectedRange) {
    clearTimelineRange();
    return;
  }
  const step = current.score.ppq / 2;
  const positions = {
    ArrowLeft: playheadTick - step, ArrowDown: playheadTick - step,
    ArrowRight: playheadTick + step, ArrowUp: playheadTick + step,
    Home: 0, End: current.score.length_ticks,
  };
  const tick = positions[event.key];
  if (typeof tick !== "number") return;
  event.preventDefault();
  const resume = !!playback;
  stopPlayback();
  setPlayhead(Math.round(tick));
  revealPlayhead();
  if (resume) startPlayback();
};

function rollTickFromClientX(roll, clientX, snap = true) {
  const { ppq, length_ticks: length } = current.score;
  const step = ppq / 2;
  const raw = Math.max(0, Math.min(length, (clientX - roll.getBoundingClientRect().left) / pixelsPerQuarter * ppq));
  if (!snap) return Math.round(raw);
  return Math.max(0, Math.min(length, Math.round(raw / step) * step));
}

function attachRollCanvasInteractions(rollId) {
  const roll = byId(rollId);
  if (!roll) return;

  roll.addEventListener("pointerdown", (event) => {
    if (!current || !event.isPrimary || event.button !== 0) return;
    if (event.target.closest(".note, .note-resize, #vocal-phrase-strip")) return;

    const edgeEl = event.target.closest(".range-edge[data-range-edge]");
    if (edgeEl && selectedRange) {
      event.preventDefault();
      event.stopPropagation();
      roll.setPointerCapture(event.pointerId);
      rangeDrag = {
        pointerId: event.pointerId,
        roll,
        edge: edgeEl.dataset.rangeEdge,
        fixedTick: edgeEl.dataset.rangeEdge === "left" ? selectedRange[1] : selectedRange[0],
      };
      return;
    }

    const track = rollId === "split-piano-roll"
      ? (typeof getSplitTrack === "function" ? getSplitTrack() : null)
      : getSelectedTrack();
    if (!track) return;

    event.preventDefault();
    activeRollTrackRole = track.role;
    roll.setPointerCapture(event.pointerId);

    const rect = roll.getBoundingClientRect();
    const rowHeight = basePitchRow * zoom;
    const startX = event.clientX - rect.left;
    const startY = event.clientY - rect.top;
    const startTick = rollTickFromClientX(roll, event.clientX, !event.altKey);
    const baseSelection = (event.shiftKey && selectionTrackRole === track.role) ? new Set(selectedNoteIds) : new Set();

    marqueeDrag = {
      pointerId: event.pointerId,
      roll,
      track,
      startClientX: event.clientX,
      startClientY: event.clientY,
      startX,
      startY,
      startTick,
      baseSelection,
      hadSelection: selectedNoteIds.size > 0,
      active: false,
      rowHeight,
    };
  });

  roll.addEventListener("pointermove", (event) => {
    if (rangeDrag?.pointerId === event.pointerId && rangeDrag.roll === roll) {
      const { ppq, length_ticks: length } = current.score;
      const step = ppq / 2;
      const minSpan = event.altKey ? 1 : step;
      let cursorTick = rollTickFromClientX(roll, event.clientX, !event.altKey);
      if (rangeDrag.edge === "left") {
        cursorTick = Math.min(rangeDrag.fixedTick - minSpan, Math.max(0, cursorTick));
        selectedRange = [cursorTick, rangeDrag.fixedTick];
      } else {
        cursorTick = Math.max(rangeDrag.fixedTick + minSpan, Math.min(length, cursorTick));
        selectedRange = [rangeDrag.fixedTick, cursorTick];
      }
      renderTimelineSelection();
      return;
    }

    if (marqueeDrag?.pointerId !== event.pointerId || marqueeDrag.roll !== roll) return;
    const dx = event.clientX - marqueeDrag.startClientX;
    const dy = event.clientY - marqueeDrag.startClientY;
    if (!marqueeDrag.active && Math.hypot(dx, dy) < 4) return;

    if (!marqueeDrag.active) {
      marqueeDrag.active = true;
      document.body.classList.add("marquee-selecting");
    }

    const { ppq, length_ticks: length } = current.score;
    const step = ppq / 2;
    const rect = roll.getBoundingClientRect();
    const curX = Math.max(0, Math.min(rect.width, event.clientX - rect.left));
    const curY = Math.max(0, Math.min(rect.height, event.clientY - rect.top));
    const minX = Math.min(marqueeDrag.startX, curX);
    const maxX = Math.max(marqueeDrag.startX, curX);
    const minY = Math.min(marqueeDrag.startY, curY);
    const maxY = Math.max(marqueeDrag.startY, curY);

    let endTick = rollTickFromClientX(roll, event.clientX, !event.altKey);
    let t0 = Math.min(marqueeDrag.startTick, endTick);
    let t1 = Math.max(marqueeDrag.startTick, endTick);
    const minSpan = event.altKey ? 1 : step;
    if (t1 - t0 < minSpan) {
      if (t0 + minSpan <= length) t1 = t0 + minSpan;
      else t0 = Math.max(0, t1 - minSpan);
    }

    const pureHorizontalSwipe = Math.abs(dy) < marqueeDrag.rowHeight * 0.65 && Math.abs(dx) >= 20;
    const pMax = pureHorizontalSwipe ? 127 : Math.max(0, Math.min(127, 127 - Math.floor(minY / marqueeDrag.rowHeight)));
    const pMin = pureHorizontalSwipe ? 0 : Math.max(0, Math.min(127, 127 - Math.floor(Math.max(0, maxY - 1) / marqueeDrag.rowHeight)));

    const box = roll.querySelector(".marquee-selection");
    if (box) {
      box.classList.add("active");
      box.style.left = `${minX}px`;
      box.style.width = `${Math.max(2, maxX - minX)}px`;
      box.style.top = pureHorizontalSwipe ? "0px" : `${minY}px`;
      box.style.height = pureHorizontalSwipe ? "100%" : `${Math.max(4, maxY - minY)}px`;
    }

    selectedRange = [t0, t1];
    selectionTrackRole = marqueeDrag.track.role;
    const nextIds = new Set(marqueeDrag.baseSelection);
    for (const note of marqueeDrag.track.notes) {
      const noteEnd = note.tick + note.duration;
      if (noteEnd > t0 && note.tick < t1 && note.pitch >= pMin && note.pitch <= pMax) {
        nextIds.add(note.id);
      }
    }
    selectedNoteIds = nextIds;
    syncNoteSelectionClasses();
    renderTimelineSelection();
  });

  const finishCanvasGesture = (event) => {
    if (rangeDrag?.pointerId === event.pointerId && rangeDrag.roll === roll) {
      rangeDrag = null;
      return;
    }
    if (marqueeDrag?.pointerId !== event.pointerId || marqueeDrag.roll !== roll) return;
    const drag = marqueeDrag;
    marqueeDrag = null;
    document.body.classList.remove("marquee-selecting");
    roll.querySelector(".marquee-selection")?.classList.remove("active");

    if (!drag.active) {
      if (drag.hadSelection) {
        resetNoteSelection();
      } else if (selectedRange) {
        clearTimelineRange();
      }
      updateEditorTips();
      return;
    }
    suppressNextRollClick = true;
    setTimeout(() => { suppressNextRollClick = false; }, 0);
    inspectSelection();
  };

  roll.addEventListener("pointerup", finishCanvasGesture);
  roll.addEventListener("lostpointercapture", finishCanvasGesture);
}

attachRollCanvasInteractions("piano-roll");
attachRollCanvasInteractions("split-piano-roll");

function selectNotesInTimelineRange() {
  if (!current || !selectedRange) return false;
  const { track } = getActiveRollContext();
  if (!track) return false;
  const [t0, t1] = selectedRange;
  const matched = track.notes.filter((n) => (n.tick + n.duration) > t0 && n.tick < t1);
  selectionTrackRole = matched.length ? track.role : null;
  selectedNoteIds = new Set(matched.map((n) => n.id));
  syncNoteSelectionClasses();
  inspectSelection();
  if (typeof setPlaybackStatus === "function") {
    setPlaybackStatus(matched.length ? `已在「${track.name}」选中段内 ${matched.length} 个音符` : `「${track.name}」该时间段内没有音符`);
  }
  return matched.length > 0;
}

function selectAllNotesInActiveContext() {
  if (!current) return false;
  const { track } = getActiveRollContext();
  if (!track || !track.notes.length) return false;
  if (selectedRange) {
    const [t0, t1] = selectedRange;
    const inRange = track.notes.filter((n) => (n.tick + n.duration) > t0 && n.tick < t1);
    const alreadyExactRange = inRange.length > 0
      && selectionTrackRole === track.role
      && selectedNoteIds.size === inRange.length
      && inRange.every((n) => selectedNoteIds.has(n.id));
    if (inRange.length && !alreadyExactRange) {
      selectionTrackRole = track.role;
      selectedNoteIds = new Set(inRange.map((n) => n.id));
      syncNoteSelectionClasses();
      inspectSelection();
      return true;
    }
  }
  selectionTrackRole = track.role;
  selectedNoteIds = new Set(track.notes.map((n) => n.id));
  syncNoteSelectionClasses();
  inspectSelection();
  return true;
}

function deleteSelectedNotes() {
  const track = getSelectionTrack();
  const notes = getSelectedNotesList(track);
  if (!track || !notes.length) return false;
  const removeIds = new Set(notes.map((n) => n.id));
  track.notes = track.notes.filter((n) => !removeIds.has(n.id));
  markScoreDirty(notes.length > 1 ? `删除 ${notes.length} 个音符` : "删除音符");
  resetNoteSelection();
  renderScore();
  if (typeof setPlaybackStatus === "function") setPlaybackStatus(`已删除 ${notes.length} 个音符`);
  return true;
}

function transposeSelectedNotes(semitones) {
  const track = getSelectionTrack();
  const notes = getSelectedNotesList(track);
  if (!track || !notes.length || !semitones) return false;
  const snapshots = notes.map((n) => ({ note: n, tick: n.tick, pitch: n.pitch, duration: n.duration }));
  const res = applyBatchNoteMove(snapshots, 0, semitones, current.score.ppq, current.score.length_ticks, true);
  if (!res.moved) return false;
  markScoreDirty(notes.length > 1 ? `批量移调 ${notes.length} 个音符` : "移调音符");
  renderScore();
  return true;
}

function nudgeSelectedTick(deltaTick) {
  const track = getSelectionTrack();
  const notes = getSelectedNotesList(track);
  if (!track || !notes.length || !deltaTick) return false;
  const snapshots = notes.map((n) => ({ note: n, tick: n.tick, pitch: n.pitch, duration: n.duration }));
  const res = applyBatchNoteMove(snapshots, deltaTick, 0, current.score.ppq, current.score.length_ticks, true);
  if (!res.moved) return false;
  if (isVocalTrack(track)) {
    enforceMonophonyOnTrack(track, new Set(notes.map((n) => n.id)));
    selectedNoteIds = new Set([...selectedNoteIds].filter((id) => track.notes.some((n) => n.id === id)));
  }
  markScoreDirty(notes.length > 1 ? `微移 ${notes.length} 个音符` : "微移音符");
  renderScore();
  return true;
}

function buildClipboardFromTrackNotes(track, notes, explicitBaseTick) {
  if (!track || !notes.length) return null;
  const baseTick = explicitBaseTick ?? Math.min(...notes.map((n) => n.tick));
  const maxEnd = Math.max(...notes.map((n) => n.tick + n.duration));
  const ppq = current?.score?.ppq ?? 480;
  return {
    sourceRole: track.role,
    sourceName: track.name,
    sourceIsVocal: isVocalTrack(track),
    baseTick,
    spanTicks: Math.max(ppq / 2, maxEnd - baseTick),
    notes: [...notes]
      .sort((a, b) => (a.tick - b.tick) || (a.pitch - b.pitch))
      .map((n) => ({
        offsetTick: n.tick - baseTick,
        pitch: n.pitch,
        duration: n.duration,
        velocity: n.velocity,
        vocal: n.vocal ? structuredClone(n.vocal) : undefined,
      })),
  };
}

function resolveActionNotes() {
  const selTrack = getSelectionTrack();
  const selNotes = getSelectedNotesList(selTrack);
  if (selTrack && selNotes.length) {
    return { track: selTrack, notes: selNotes, fromRange: false, explicitBaseTick: undefined };
  }
  if (selectedRange) {
    const { track } = getActiveRollContext();
    if (track) {
      const [t0, t1] = selectedRange;
      const notes = track.notes.filter((n) => (n.tick + n.duration) > t0 && n.tick < t1);
      if (notes.length) return { track, notes, fromRange: true, explicitBaseTick: t0 };
    }
  }
  return { track: null, notes: [], fromRange: false, explicitBaseTick: undefined };
}

function pasteClipboardIntoTrack(clipboard, targetTrack, targetTick) {
  if (!clipboard?.notes?.length || !targetTrack || !current?.score) {
    return { addedIds: new Set(), skipped: 0 };
  }
  const length = current.score.length_ticks;
  const targetVocal = isVocalTrack(targetTrack);
  const addedIds = new Set();
  let skipped = 0;
  for (const item of clipboard.notes) {
    if (targetTrack.notes.length >= 4096) {
      skipped += clipboard.notes.length - addedIds.size;
      break;
    }
    let tick = Math.round(targetTick + item.offsetTick);
    let end = tick + item.duration;
    if (end <= 0 || tick >= length) {
      skipped++;
      continue;
    }
    if (tick < 0) tick = 0;
    if (end > length) end = length;
    const duration = end - tick;
    if (duration < 1) {
      skipped++;
      continue;
    }
    const id = makeUniqueNoteId(targetTrack);
    const created = { id, pitch: item.pitch, tick, duration, velocity: item.velocity };
    if (targetVocal && item.vocal) created.vocal = structuredClone(item.vocal);
    targetTrack.notes.push(created);
    addedIds.add(id);
  }
  if (targetVocal && addedIds.size) {
    enforceMonophonyOnTrack(targetTrack, addedIds);
    for (const id of [...addedIds]) {
      if (!targetTrack.notes.some((n) => n.id === id)) addedIds.delete(id);
    }
  }
  return { addedIds, skipped };
}

function copySelectionOrRange() {
  if (!current) return false;
  const { track, notes, explicitBaseTick } = resolveActionNotes();
  if (!track || !notes.length) {
    if (typeof setPlaybackStatus === "function") setPlaybackStatus("请先选中音符或时间段内包含音符的区段");
    return false;
  }
  noteClipboard = buildClipboardFromTrackNotes(track, notes, explicitBaseTick);
  updateEditorTips();
  if (typeof setPlaybackStatus === "function") {
    setPlaybackStatus(`已复制「${track.name}」的 ${notes.length} 个音符`);
  }
  return true;
}

function cutSelectionOrRange() {
  if (!current) return false;
  const { track, notes, explicitBaseTick } = resolveActionNotes();
  if (!track || !notes.length) return false;
  noteClipboard = buildClipboardFromTrackNotes(track, notes, explicitBaseTick);
  const cutIds = new Set(notes.map((n) => n.id));
  track.notes = track.notes.filter((n) => !cutIds.has(n.id));
  markScoreDirty(`剪切 ${notes.length} 个音符`);
  resetNoteSelection();
  renderScore();
  if (typeof setPlaybackStatus === "function") {
    setPlaybackStatus(`已剪切「${track.name}」的 ${notes.length} 个音符，可切轨并取点后 Ctrl+V 粘贴`);
  }
  return true;
}

function pasteClipboardAtPlayhead() {
  if (!current || !noteClipboard?.notes?.length) return false;
  const { track } = getActiveRollContext();
  if (!track) return false;
  const { addedIds, skipped } = pasteClipboardIntoTrack(noteClipboard, track, playheadTick);
  if (!addedIds.size) {
    if (typeof setPlaybackStatus === "function") setPlaybackStatus("目标位置超出曲尾或轨道容量已满，未粘贴");
    return false;
  }
  activeRollTrackRole = track.role;
  selectionTrackRole = track.role;
  selectedNoteIds = addedIds;
  markScoreDirty(`粘贴 ${addedIds.size} 个音符到${track.name}`);
  renderScore();
  if (typeof setPlaybackStatus === "function") {
    const crossHint = noteClipboard.sourceRole !== track.role ? `（跨轨自「${noteClipboard.sourceName}」）` : "";
    const skipHint = skipped ? `，${skipped} 个越界已略过` : "";
    setPlaybackStatus(`已粘贴 ${addedIds.size} 个音符到「${track.name}」${crossHint}${skipHint}`);
  }
  return true;
}

function duplicateSelectionOrRange() {
  if (!current) return false;
  const { track, notes, fromRange, explicitBaseTick } = resolveActionNotes();
  if (!track || !notes.length) return false;
  const clip = buildClipboardFromTrackNotes(track, notes, explicitBaseTick);
  if (!clip) return false;
  const span = fromRange && selectedRange ? Math.max(clip.spanTicks, selectedRange[1] - selectedRange[0]) : clip.spanTicks;
  const targetTick = clip.baseTick + span;
  const { addedIds } = pasteClipboardIntoTrack(clip, track, targetTick);
  if (!addedIds.size) {
    if (typeof setPlaybackStatus === "function") setPlaybackStatus("曲尾空间不足，无法继续顺延复用");
    return false;
  }
  activeRollTrackRole = track.role;
  selectionTrackRole = track.role;
  selectedNoteIds = addedIds;
  markScoreDirty(`顺延复制 ${addedIds.size} 个音符`);
  renderScore();
  if (typeof setPlaybackStatus === "function") setPlaybackStatus(`已顺延复制 ${addedIds.size} 个音符`);
  return true;
}

function crossTrackTransferSelected(targetRole, mode = "copy") {
  if (!current || !targetRole) return false;
  const { track, notes, explicitBaseTick } = resolveActionNotes();
  const target = current.score.tracks.find((t) => t.role === targetRole);
  if (!track || !notes.length || !target || target === track) return false;
  const clip = buildClipboardFromTrackNotes(track, notes, explicitBaseTick);
  const { addedIds, skipped } = pasteClipboardIntoTrack(clip, target, clip.baseTick);
  if (!addedIds.size) {
    if (typeof setPlaybackStatus === "function") setPlaybackStatus("目标轨道已满或越界，操作未完成");
    return false;
  }
  if (mode === "move") {
    const removeIds = new Set(notes.map((n) => n.id));
    track.notes = track.notes.filter((n) => !removeIds.has(n.id));
    selectionTrackRole = target.role;
    selectedNoteIds = addedIds;
    activeRollTrackRole = target.role;
    if (current.trackRole !== target.role && splitTrackRole !== target.role) {
      current.trackRole = target.role;
    }
  }
  markScoreDirty(mode === "move" ? `跨轨移动 ${addedIds.size} 个音符` : `跨轨复制 ${addedIds.size} 个音符`);
  renderScore();
  if (typeof setPlaybackStatus === "function") {
    const verb = mode === "move" ? "移动" : "复制";
    const skipHint = skipped ? `（${skipped} 个略过）` : "";
    setPlaybackStatus(`已${verb} ${addedIds.size} 个音符到「${target.name}」${skipHint}`);
  }
  return true;
}

document.addEventListener("keydown", (event) => {
  if (event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
  if (!current || byId("tab-editor")?.hidden) return;
  if (byId("instrument-picker-dialog")?.open || byId("new-project-dialog")?.open || byId("vocal-arrange-dialog")?.open) return;
  if (timelineDrag || rangeDrag || marqueeDrag || trackDrag || (typeof pitchEnvelopeDrag !== "undefined" && pitchEnvelopeDrag)) return;
  const target = event.target;
  if (target instanceof HTMLElement) {
    if (target.isContentEditable || target.closest("textarea, select")) return;
    const input = target.closest("input");
    if (input && !["range", "checkbox", "radio", "button", "submit", "reset"].includes(input.type)) return;
  }

  const mod = event.ctrlKey || event.metaKey;
  const key = event.key.toLowerCase();
  if (mod && !event.altKey) {
    if (key === "a") {
      if (selectAllNotesInActiveContext()) event.preventDefault();
      return;
    }
    if (key === "c") {
      if (resolveActionNotes().notes.length) {
        event.preventDefault();
        copySelectionOrRange();
      }
      return;
    }
    if (key === "x") {
      if (resolveActionNotes().notes.length) {
        event.preventDefault();
        cutSelectionOrRange();
      }
      return;
    }
    if (key === "v") {
      if (noteClipboard?.notes?.length) {
        event.preventDefault();
        pasteClipboardAtPlayhead();
      }
      return;
    }
    if (key === "d") {
      if (resolveActionNotes().notes.length) {
        event.preventDefault();
        duplicateSelectionOrRange();
      }
      return;
    }
    return;
  }

  if (target === ruler) return;

  if (!event.ctrlKey && !event.metaKey && !event.altKey && (event.key === "Delete" || event.key === "Backspace")) {
    if (selectedNoteIds.size) {
      event.preventDefault();
      deleteSelectedNotes();
    }
    return;
  }

  if (!event.ctrlKey && !event.metaKey && !event.altKey && selectedNoteIds.size) {
    if (event.key === "ArrowUp") {
      event.preventDefault();
      transposeSelectedNotes(event.shiftKey ? 12 : 1);
      return;
    }
    if (event.key === "ArrowDown") {
      event.preventDefault();
      transposeSelectedNotes(event.shiftKey ? -12 : -1);
      return;
    }
    if (event.key === "ArrowLeft") {
      event.preventDefault();
      nudgeSelectedTick(-(current.score.ppq / 2));
      return;
    }
    if (event.key === "ArrowRight") {
      event.preventDefault();
      nudgeSelectedTick(current.score.ppq / 2);
      return;
    }
    if (event.key === "Escape") {
      resetNoteSelection();
      return;
    }
  }

  if (event.key === "Escape" && selectedRange) {
    clearTimelineRange();
  }
});

const trackPanel = byId("track-panel");
const trackDivider = byId("track-divider");
const editorWorkspace = trackDivider.parentElement;
let trackResize;

function trackWidthRange() {
  const style = getComputedStyle(editorWorkspace);
  const width = (property) => parseFloat(style.getPropertyValue(property));
  const min = width("--track-min-width");
  const available = editorWorkspace.clientWidth - width("--assistant-column-width")
    - width("--divider-width") - width("--editor-min-width");
  return { min, max: Math.max(min, Math.min(width("--track-max-width"), available)) };
}

function updateTrackDivider() {
  if (!trackDivider.getClientRects().length) return;
  const { min, max } = trackWidthRange();
  trackDivider.setAttribute("aria-valuemin", min);
  trackDivider.setAttribute("aria-valuemax", max);
  trackDivider.setAttribute("aria-valuenow", trackPanel.offsetWidth);
}

function resizeTrackPanel(width) {
  const { min, max } = trackWidthRange();
  editorWorkspace.style.setProperty("--track-width", `${Math.min(max, Math.max(min, width))}px`);
  updateTrackDivider();
}

trackDivider.onpointerdown = (event) => {
  if (!event.isPrimary || event.button !== 0 || trackResize) return;
  event.preventDefault();
  trackDivider.focus({ preventScroll: true });
  trackDivider.setPointerCapture(event.pointerId);
  trackResize = { pointerId: event.pointerId, x: event.clientX, width: trackPanel.offsetWidth };
  trackDivider.classList.add("dragging");
  editorWorkspace.classList.add("resizing-tracks");
};
trackDivider.onpointermove = (event) => {
  if (trackResize?.pointerId === event.pointerId) {
    resizeTrackPanel(trackResize.width + event.clientX - trackResize.x);
  }
};
trackDivider.onlostpointercapture = () => {
  trackResize = undefined;
  trackDivider.classList.remove("dragging");
  editorWorkspace.classList.remove("resizing-tracks");
};
trackDivider.onkeydown = (event) => {
  const { min, max } = trackWidthRange();
  const width = trackPanel.offsetWidth;
  const sizes = { ArrowLeft: width - 16, ArrowRight: width + 16, Home: min, End: max };
  if (!Object.hasOwn(sizes, event.key)) return;
  event.preventDefault();
  resizeTrackPanel(sizes[event.key]);
};
const trackLayoutObserver = new ResizeObserver(updateTrackDivider);
trackLayoutObserver.observe(editorWorkspace);
trackLayoutObserver.observe(trackPanel);

byId("split-track-select")?.addEventListener("change", (event) => {
  const role = event.target.value;
  if (!role || !current) return;
  splitTrackRole = role;
  activeRollTrackRole = role;
  renderScore();
  revealSplitTrack();
});

byId("split-swap-btn")?.addEventListener("click", () => {
  if (!current || !splitTrackRole) return;
  const topRole = current.trackRole;
  current.trackRole = splitTrackRole;
  splitTrackRole = topRole;
  resetNoteSelection();
  renderScore();
  revealTrack();
  revealSplitTrack();
});

byId("split-close-btn")?.addEventListener("click", () => {
  splitTrackRole = null;
  renderScore();
});

const splitDivider = byId("split-piano-divider");
let splitResize;
if (splitDivider) {
  splitDivider.onpointerdown = (event) => {
    if (!event.isPrimary || event.button !== 0 || splitResize) return;
    event.preventDefault();
    splitDivider.setPointerCapture(event.pointerId);
    splitResize = {
      pointerId: event.pointerId,
      y: event.clientY,
      topHeight: byId("piano-roll-wrap").offsetHeight,
      bottomHeight: byId("split-piano-wrap").offsetHeight,
    };
    splitDivider.classList.add("dragging");
    document.body.classList.add("resizing-split");
  };
  splitDivider.onpointermove = (event) => {
    if (splitResize?.pointerId !== event.pointerId) return;
    const dy = event.clientY - splitResize.y;
    const total = splitResize.topHeight + splitResize.bottomHeight;
    const minH = 140;
    const nextTop = Math.max(minH, Math.min(total - minH, splitResize.topHeight + dy));
    const nextBottom = Math.max(minH, total - nextTop);
    const stack = byId("piano-roll-stack");
    stack.style.setProperty("--split-top-height", `${nextTop}px`);
    stack.style.setProperty("--split-bottom-height", `${nextBottom}px`);
  };
  splitDivider.onlostpointercapture = () => {
    splitResize = undefined;
    splitDivider.classList.remove("dragging");
    document.body.classList.remove("resizing-split");
  };
}
