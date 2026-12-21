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
  const selected = document.querySelector(".note.selected")?.dataset.id;
  const ratio = nextZoom / zoom;
  zoom = nextZoom;
  pixelsPerQuarter = basePixelsPerQuarter * zoom;
  renderPianoFor(current.plan);
  renderNotes();
  if (selected !== undefined) {
    [...document.querySelectorAll("#notes-layer .note, #split-notes-layer .note")]
      .find((element) => element.dataset.id === selected)?.classList.add("selected");
  }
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
  if (!track || event.target.closest(".note")) return;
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
  const ids = new Set(track.notes.map((note) => note.id));
  let index = track.notes.length + 1;
  while (ids.has(`${track.role}-${index}`)) index++;
  const note = { id: `${track.role}-${index}`, pitch, tick, duration: Math.min(step, length - tick), velocity: 80 };
  track.notes.push(note);
  markScoreDirty("添加音符");
  renderScore();
  const element = byId(layerId)?.lastElementChild;
  if (element) inspectNote(track, note, element);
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
    element.dataset.id = note.id;
    element.dataset.trackRole = track.role;
    element.style.left = `${note.tick / current.score.ppq * pixelsPerQuarter}px`;
    positionPitch(element, note.pitch);
    element.style.width = `${Math.max(8, note.duration / current.score.ppq * pixelsPerQuarter)}px`;
    element.title = `${track.name} · ${note.id} · 音高 ${note.pitch}`;
    if (vocal) renderVocalNoteLabel(element, note, track);
    element.onclick = (event) => {
      event.stopPropagation();
      inspectNote(track, note, element);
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
}

function positionPitch(element, pitch) {
  element.style.top = `calc(${127 - pitch} * var(--pitch-row) + 3px)`;
  element.classList.toggle("vocal-note-at-top", pitch === 127);
}

function resetNoteSelection() {
  clearVocalProperties();
  byId("note-inspector").textContent = "未选中音符 · 双击空白处添加音符，拖动时吸附八分音符网格。";
  const noteProperties = byId("note-properties");
  if (noteProperties) noteProperties.hidden = true;
  for (const input of document.querySelectorAll("[data-note-field]")) {
    input.disabled = true;
    input.value = "";
    input.onchange = null;
  }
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

function startNoteGesture(event, element, track, note, side, rollId = "piano-roll") {
  if (event.button !== 0 || !event.isPrimary) return;
  event.preventDefault();
  inspectNote(track, note, element);
  element.setPointerCapture(event.pointerId);

  const { tick, pitch, duration } = note;
  const { ppq, length_ticks: length } = current.score;
  const step = ppq / 2;
  const rowHeight = basePitchRow * zoom;
  const roll = byId(rollId) ?? byId("piano-roll");
  const origin = roll.getBoundingClientRect();
  const startX = event.clientX - origin.left;
  const startY = event.clientY - origin.top;
  const snap = (target, min, max, fallback) => {
    const first = Math.ceil(min / step);
    const last = Math.floor(max / step);
    if (first > last) return fallback;
    return Math.max(first, Math.min(last, Math.round(target / step))) * step;
  };

  let changed = false;
  const move = (pointer) => {
    if (pointer.pointerId !== event.pointerId) return;
    const rect = roll.getBoundingClientRect();
    const dx = pointer.clientX - rect.left - startX;
    const dy = pointer.clientY - rect.top - startY;
    const delta = dx / pixelsPerQuarter * ppq;
    const end = tick + duration;
    // Short generated notes can be extended without imposing an eighth-note minimum.
    if (side === "left") {
      note.tick = dx ? snap(tick + delta, 0, end - 1, tick) : tick;
      note.duration = end - note.tick;
    } else if (side === "right") {
      note.duration = dx ? snap(end + delta, tick + 1, length, end) - tick : duration;
    } else {
      note.tick = dx ? snap(tick + delta, 0, length - duration, tick) : tick;
      note.pitch = Math.max(0, Math.min(127, pitch - Math.round(dy / rowHeight)));
    }
    element.style.left = `${note.tick / ppq * pixelsPerQuarter}px`;
    element.style.width = `${Math.max(8, note.duration / ppq * pixelsPerQuarter)}px`;
    positionPitch(element, note.pitch);
    syncNoteProperties(note);
    changed = note.tick !== tick || note.pitch !== pitch || note.duration !== duration;
    if (typeof previewScoreDirty === "function") previewScoreDirty(changed);
  };
  const finish = () => {
    element.removeEventListener("pointermove", move);
    if (changed) markScoreDirty(side ? "调整音符时值" : "移动音符");
  };
  element.addEventListener("pointermove", move);
  element.addEventListener("lostpointercapture", finish, { once: true });
}

function inspectNote(track, note, element) {
  document.querySelectorAll(".note.selected").forEach((item) => item.classList.remove("selected")); element.classList.add("selected");
  const inspector = byId("note-inspector"); inspector.replaceChildren();
  const label = document.createElement("strong");
  label.textContent = `${track.name} · ${note.id}`;
  setNoteProperties(track, note);
  const remove = document.createElement("button"); remove.className = "secondary"; remove.textContent = "删除"; remove.onclick = () => { track.notes = track.notes.filter((item) => item !== note); markScoreDirty("删除音符"); resetNoteSelection(); renderScore(); inspector.textContent = "音符已删除"; };
  inspector.append(label, remove);
  const otherTracks = (current?.score?.tracks ?? []).filter((t) => t !== track);
  if (otherTracks.length) {
    const copySelect = document.createElement("select");
    copySelect.className = "note-copy-select";
    copySelect.ariaLabel = "复制音符到其他轨道";
    copySelect.add(new Option("复制到轨…", ""));
    for (const target of otherTracks) copySelect.add(new Option(`→ ${target.name}`, target.role));
    copySelect.onchange = () => {
      const target = otherTracks.find((t) => t.role === copySelect.value);
      copySelect.value = "";
      if (!target) return;
      const ids = new Set(target.notes.map((n) => n.id));
      let idx = target.notes.length + 1;
      while (ids.has(`${target.role}-${idx}`)) idx++;
      const cloned = { id: `${target.role}-${idx}`, pitch: note.pitch, tick: note.tick, duration: note.duration, velocity: note.velocity };
      if (isVocalTrack(target) && note.vocal) cloned.vocal = structuredClone(note.vocal);
      target.notes.push(cloned);
      markScoreDirty("复制音符");
      renderScore();
      byId("playback-status").textContent = `已复制音符到「${target.name}」`;
    };
    inspector.append(copySelect);
  }
}

const ruler = byId("bar-ruler");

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
  const rangeMode = timelineMode === "range";
  let highlight = selectedRange;
  if (rangeMode && rangeCursor !== undefined && (!selectedRange || rangeAnchor !== undefined)) {
    const anchor = rangeAnchor ?? rangeCursor;
    highlight = [Math.min(anchor, rangeCursor), Math.max(anchor, rangeCursor)];
  }
  for (const w of [wrap, byId("split-piano-wrap")]) {
    if (!w) continue;
    w.classList.toggle("has-timeline-selection", !!highlight && !!current);
    if (highlight && current) {
      const scale = pixelsPerQuarter / current.score.ppq;
      w.style.setProperty("--range-left", `${highlight[0] * scale}px`);
      w.style.setProperty("--range-width", `${Math.max(1, (highlight[1] - highlight[0]) * scale)}px`);
    }
  }
  ruler.classList.toggle("range-mode", rangeMode);
  ruler.title = rangeMode ? "点击两个位置，或拖动选择时间段" : "点击或拖动定位试听起点";
  ruler.setAttribute("aria-label", rangeMode ? "选段位置，按 Enter 确定端点" : "播放位置");
  ruler.setAttribute("aria-valuenow", Math.round(rangeMode ? rangeCursor ?? selectedRange?.[1] ?? playheadTick : playheadTick));
  byId("range-context").hidden = !selectedRange && rangeAnchor === undefined;
  let rangeBarHint = "";
  if (selectedRange && current) {
    const barTicks = ticksPerBar(current.plan.meter, current.score.ppq);
    const firstBar = Math.floor(selectedRange[0] / barTicks) + 1;
    const lastBar = Math.floor((selectedRange[1] - 1) / barTicks) + 1;
    rangeBarHint = firstBar === lastBar ? `第 ${firstBar} 小节 · ` : `第 ${firstBar}–${lastBar} 小节 · `;
  }
  byId("range-context-text").textContent = selectedRange ? `AI 上下文：${rangeBarHint}tick ${selectedRange[0]}–${selectedRange[1]}`
    : rangeAnchor === undefined ? "" : `起点：tick ${rangeAnchor}。请选择终点。`;
  updateInfillPanel();
}

function clearTimelineRange() {
  const pointerId = timelineDrag?.pointerId;
  timelineDrag = null;
  if (pointerId !== undefined && ruler.hasPointerCapture(pointerId)) ruler.releasePointerCapture(pointerId);
  selectedRange = undefined;
  rangeAnchor = undefined;
  rangeCursor = undefined;
  infillSelectionKey = "";
  infillTrackSelection.clear();
  renderTimelineSelection();
}

for (const mode of ["point", "range"]) {
  byId(`timeline-${mode}`).onclick = () => {
    if (timelineMode === mode) return;
    byId(`timeline-${timelineMode}`).setAttribute("aria-pressed", "false");
    timelineMode = mode;
    byId(`timeline-${timelineMode}`).setAttribute("aria-pressed", "true");
    clearTimelineRange();
    if (mode === "range" && !localMidiHealth) refreshLocalMidiHealth();
  };
}
byId("clear-range").onclick = () => {
  clearTimelineRange();
  byId("prompt").focus();
};

function setPlayhead(tick) {
  playheadTick = Math.max(0, Math.min(tick, current?.score.length_ticks ?? 0));
  const x = playheadTick / (current?.score.ppq ?? 1) * pixelsPerQuarter;
  byId("piano-roll-wrap").style.setProperty("--playhead-x", `${x}px`);
  byId("split-piano-wrap")?.style.setProperty("--playhead-x", `${x}px`);
  if (timelineMode === "point") ruler.setAttribute("aria-valuenow", Math.round(playheadTick));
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

function rangeTickFromPointer(event) {
  const x = event.clientX - ruler.getBoundingClientRect().left;
  return Math.max(0, Math.min(current.score.length_ticks, Math.round(x / pixelsPerQuarter * current.score.ppq)));
}

function chooseRangeEndpoint(tick) {
  if (rangeAnchor === undefined) {
    selectedRange = undefined;
    rangeAnchor = tick;
    rangeCursor = tick;
  } else if (rangeAnchor !== tick) {
    selectedRange = [Math.min(rangeAnchor, tick), Math.max(rangeAnchor, tick)];
    rangeAnchor = undefined;
    rangeCursor = undefined;
  } else {
    rangeCursor = tick;
  }
  renderTimelineSelection();
}

ruler.onpointerdown = (event) => {
  if (!current || !event.isPrimary || event.button !== 0) return;
  ruler.focus({ preventScroll: true });
  ruler.setPointerCapture(event.pointerId);
  if (timelineMode === "range") {
    timelineDrag = { pointerId: event.pointerId, start: rangeTickFromPointer(event), x: event.clientX };
    return;
  }
  timelineDrag = { pointerId: event.pointerId, resume: !!playback };
  stopPlayback();
  seekFromPointer(event);
};
ruler.onpointermove = (event) => {
  if (timelineDrag?.pointerId !== event.pointerId) return;
  if (timelineMode === "range") {
    if (rangeAnchor === undefined && Math.abs(event.clientX - timelineDrag.x) >= 4) {
      selectedRange = undefined;
      rangeAnchor = timelineDrag.start;
    }
    if (rangeAnchor === undefined) return;
    rangeCursor = rangeTickFromPointer(event);
    renderTimelineSelection();
  } else seekFromPointer(event);
};
ruler.onpointerup = (event) => {
  if (timelineDrag?.pointerId !== event.pointerId) return;
  if (timelineMode === "range") {
    const tick = rangeTickFromPointer(event);
    if (rangeAnchor === undefined && Math.abs(event.clientX - timelineDrag.x) >= 4) rangeAnchor = timelineDrag.start;
    timelineDrag = null;
    chooseRangeEndpoint(tick);
    return;
  }
  seekFromPointer(event);
  const { resume } = timelineDrag;
  timelineDrag = null;
  if (resume) startPlayback();
};
ruler.onlostpointercapture = (event) => {
  if (timelineDrag?.pointerId !== event.pointerId) return;
  if (timelineMode === "range") clearTimelineRange();
  else timelineDrag = null;
};
ruler.onkeydown = (event) => {
  if (!current || timelineDrag) return;
  if (timelineMode === "range" && event.key === "Escape") {
    clearTimelineRange();
    return;
  }
  if (timelineMode === "range" && event.key === "Enter") {
    event.preventDefault();
    chooseRangeEndpoint(rangeCursor ?? selectedRange?.[1] ?? Math.round(playheadTick));
    return;
  }
  const step = current.score.ppq / 2;
  const position = timelineMode === "range" ? rangeCursor ?? selectedRange?.[1] ?? playheadTick : playheadTick;
  const positions = {
    ArrowLeft: position - step, ArrowDown: position - step,
    ArrowRight: position + step, ArrowUp: position + step,
    Home: 0, End: current.score.length_ticks,
  };
  const tick = positions[event.key];
  if (typeof tick !== "number") return;
  event.preventDefault();
  if (timelineMode === "range") {
    rangeCursor = Math.max(0, Math.min(current.score.length_ticks, Math.round(tick)));
    renderTimelineSelection();
    revealPlayhead(rangeCursor);
    return;
  }
  const resume = !!playback;
  stopPlayback();
  setPlayhead(Math.round(tick));
  revealPlayhead();
  if (resume) startPlayback();
};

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
